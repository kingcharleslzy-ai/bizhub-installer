"""员工手动录入（事项 #220）：录单员存草稿，有权的人预览后入账。全部用本人账本会话，不借服务身份、不另开写账口子。

为什么这样做（方案终稿 FINAL-PLAN 第二部分，第零期核对 PHASE0-VERIFICATION，所有者 12-13 拍板一至四）：
- 员工只存草稿（docstatus=0），能不能建、改、提交由 ERPNext 角色权限判；页面不出入账按钮只是体验，不是安全边界。
- 订单入账：主管预览时读到整张草稿，入账时把这一整张（带当时的 modified）交 ``frappe.client.submit``；员工预览后
  又改过，版本对不上 ERPNext 自己拒。不用“按单号提交”（它取库里最新那份，会把后改的内容一起交上去，核对 2.2）。
- 订单入账前补齐订单负责方写单前的核对（核对 5.3）：货品在用且是库存货、数量单价、单位、行仓库和交期、不拆税企业
  不带税表、采购交期和必填付款主体；再查同往来方近 3 天的疑似重复（提示不拦，要多点一次）。
- 发货、收货只走仓内现成负责方 ``trade_core.native_fulfillment.NativeAction``：凭证键和渠道无关，手录和读单同一
  凭证号天然是同一张；员工存草稿、主管逐行比对后原地提交这张草稿（核对 3.3）。
- 订单幂等键 ``page:entry:<请求号>:<12 位内容摘要>``：首段 ``page`` 让公司动态记成“人工”（核对 4.2）；身份按“去掉
  最后一段”算，所以末尾必须是摘要，否则同一个人的单会被当成同一件；不把账号写进键（建单人在 owner 栏）。
- 取价经这里转一手只回页面要用的栏，不回进价、估价、毛利（拍板三）。员工本人会话仍能直调官方方法，这只是页面卫生。
- 丢弃草稿不物理删除：打“已弃用”标签并在时间线留一句（所有者 12-10 草稿严禁物理删除）。
"""

from __future__ import annotations

import hashlib
import json
import re
import uuid
from datetime import date, timedelta
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from backend.config import settings

# 场景：页签说法、单据、往来方栏。顺序就是页签顺序（方案 4.1）。
SCENES = (
    {"key": "sales_order", "label": "接客户订单", "doctype": "Sales Order", "party": "customer"},
    {"key": "purchase_order", "label": "采购下单", "doctype": "Purchase Order", "party": "supplier"},
    {"key": "delivery", "label": "发货出库", "doctype": "Delivery Note", "party": "customer"},
    {"key": "purchase_receipt", "label": "到货入库", "doctype": "Purchase Receipt", "party": "supplier"},
)
ORDER_PARTY = {"Sales Order": "customer", "Purchase Order": "supplier"}
ORDER_DATE = {"Sales Order": "delivery_date", "Purchase Order": "schedule_date"}
_ORDER_CHILD = {"Sales Order": "Sales Order Item", "Purchase Order": "Purchase Order Item"}
FULFILLMENT_TARGET = {"delivery": "Delivery Note", "purchase_receipt": "Purchase Receipt"}
DISCARD_TAG = "已弃用"
_KEY_PREFIX = "page:entry:"
# 取价回给页面的栏（白名单）。不回 valuation_rate、incoming_rate、毛利类；进价 last_purchase_rate 只在采购订单回。
_ITEM_FIELDS = (
    "item_code", "item_name", "description", "uom", "stock_uom", "conversion_factor", "price_list_rate",
    "rate", "discount_percentage", "discount_amount", "pricing_rules", "warehouse", "actual_qty", "projected_qty",
    "reserved_qty", "min_order_qty", "delivery_date", "schedule_date", "item_tax_template", "has_batch_no",
    "has_serial_no", "barcode", "weight_per_unit", "weight_uom", "is_stock_item",
)
_ORDER_HEADER_FIELDS = {
    "Sales Order": ("customer", "transaction_date", "delivery_date", "po_no", "currency", "selling_price_list",
                    "set_warehouse"),
    "Purchase Order": ("supplier", "transaction_date", "schedule_date", "currency", "buying_price_list",
                       "set_warehouse"),
}
_CLEARABLE_HEADER_FIELDS = ("po_no",)
_ORDER_ROW_FIELDS = ("item_code", "qty", "uom", "rate", "warehouse", "delivery_date", "schedule_date")
_DUPLICATE_DAYS = 3


class EntryRefused(ValueError):
    """这次录入不能办，原因写给本人。"""


def new_request_id() -> str:
    return str(uuid.uuid4())


def _decimal(value: Any, label: str) -> Decimal:
    try:
        parsed = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError) as exc:
        raise EntryRefused(f"{label}不是数字") from exc
    if not parsed.is_finite():
        raise EntryRefused(f"{label}不是数字")
    return parsed


def _digest(payload: Any, length: int = 12) -> str:
    return hashlib.sha256(json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode()).hexdigest()[:length]


def _request_key(prefix: str, request_id: str, content: Any) -> str:
    try:
        request = str(uuid.UUID(str(request_id)))
    except ValueError as exc:
        raise EntryRefused("请求号不对，请刷新页面重试") from exc
    return f"{prefix}{request}:{_digest(content)}"


def order_key(request_id: str, company: str, doctype: str, doc: Mapping[str, Any]) -> str:
    content = [company, doctype, doc.get(ORDER_PARTY[doctype]),
               [[row.get("item_code"), str(row.get("qty")), str(row.get("rate"))] for row in doc.get("items") or []]]
    return _request_key(_KEY_PREFIX, request_id, content)


# —— 本人、场景、主管名单 ——

async def scene_grants(erp, scenes_to_check: tuple[dict, ...] = SCENES) -> list[dict]:
    """每个场景本人能不能建、能不能入账（ERPNext 官方 has_permission 逐类问一次）。"""
    scenes = []
    for scene in scenes_to_check:
        grant = {}
        for perm in ("create", "submit"):
            answer = await erp.read_method_get("frappe.client.has_permission", doctype=scene["doctype"], docname="",
                                               perm_type=perm)
            grant[perm] = bool(isinstance(answer, dict) and answer.get("has_permission"))
        scenes.append({**scene, "can_create": grant["create"], "can_submit": grant["submit"]})
    return scenes


# 安装器给后台程序建的机器账号（bizhub-<用途>@站点），不是人，不进“交给谁”。
_MACHINE_USER = re.compile(r"bizhub-[a-z]+@.+")


async def supervisors(erp, me: str) -> list[dict]:
    """“交主管”可选的人：用本人登录，走 ERPNext 自带“指派给”对话框同一个搜人口子（后台员工都有账号表的“可选”权，
    只看得到名字），去掉本人和机器账号。

    为什么不按角色筛：账号表的角色是二级保护栏，员工看不到；通用版的程序钥匙只许核验刚登录的那个人，列不了账号
    （安装器 deploy/service_access.py；空白机实测列表 403、名单为空、交主管全被拒）。指派时 ERPNext 自己核对方
    能不能看这张单；“待入账”列表按草稿状态取，不靠指派，主管照样看得到。"""
    rows = await erp.read_method_get("frappe.desk.search.search_link", doctype="User", txt="", page_length=100)
    seen, out = {me}, []
    for row in rows if isinstance(rows, list) else []:
        user = str(row.get("value") or "").strip() if isinstance(row, Mapping) else ""
        if not user or user in seen or _MACHINE_USER.fullmatch(user):
            continue
        seen.add(user)
        out.append({"user": user, "name": str(row.get("description") or row.get("label") or "").strip() or user})
    return out


# —— 去敏取价 ——

async def _default_selling_price_list(erp) -> str:
    """全站默认销售价目表（销售设置 → 默认价目表）。

    为什么要读：客户和客户组都没设价目表时，ERPNext 官方 get_party_details 回空，get_item_details 也不自己补默认
    价目表（只在开了“用默认价目表兜底”时才补）；官方订单页是浏览器从全站默认里带出这一栏的。录入页没有官方页面的
    启动数据，用本人身份按官方口子读销售设置，口径和官方订单页一致（事项 #227，第二期验收报告第六节第 1 条）。
    销售录单角色只给销售设置只读（opening_setup 开通录单角色）；本人没这个读权就照旧留空，让员工手填。"""
    from backend.modules.platform.operations.public import LedgerError

    try:
        value = await erp.read_method_get("frappe.client.get_single_value", doctype="Selling Settings",
                                          field="selling_price_list")
    except LedgerError as exc:
        if exc.status_code == 403:
            return ""
        raise
    return str(value or "")


async def item_details(erp, *, company: str, doctype: str, item_code: str, party: str = "", qty: Any = 1,
                       uom: str = "", warehouse: str = "", transaction_date: str = "", price_list: str = "",
                       currency: str = "") -> dict:
    if doctype not in (*ORDER_PARTY, *FULFILLMENT_TARGET.values()):
        raise EntryRefused("不认这类单据")
    selling = doctype in ("Sales Order", "Delivery Note")
    ctx: dict[str, Any] = {
        "item_code": item_code, "doctype": doctype, "company": company, "qty": float(_decimal(qty or 1, "数量")),
        "conversion_rate": 1, "plc_conversion_rate": 1, "transaction_date": transaction_date or date.today().isoformat(),
        "ignore_pricing_rule": 0,
    }
    if party:
        ctx["customer" if selling else "supplier"] = party
    if uom:
        ctx["uom"] = uom
    if warehouse:
        ctx["warehouse"] = warehouse
    if not price_list and doctype == "Sales Order":
        price_list = await _default_selling_price_list(erp)
    if price_list:
        ctx["selling_price_list" if selling else "buying_price_list"] = price_list
        ctx["price_list"] = price_list
    if currency:
        ctx["currency"] = currency
        ctx["price_list_currency"] = currency
    raw = await erp.read_method("erpnext.stock.get_item_details.get_item_details", ctx=ctx)
    if not isinstance(raw, dict):
        raise EntryRefused("取不到这件货品的价格和单位")
    out = {field: raw.get(field) for field in _ITEM_FIELDS if field in raw}
    if doctype == "Purchase Order":
        out["last_purchase_rate"] = raw.get("last_purchase_rate")
    # 可卖余量 = 这一行仓库的实存 − 已被订单预留（get_item_details 自带的库存数，不另读库存表）。
    if raw.get("warehouse") and raw.get("actual_qty") is not None:
        out["sellable_qty"] = float(Decimal(str(raw.get("actual_qty") or 0)) - Decimal(str(raw.get("reserved_qty") or 0)))
    return out


# —— 订单草稿 ——

def _clean_order(doctype: str, doc: Mapping[str, Any]) -> dict:
    if doctype not in ORDER_PARTY:
        raise EntryRefused("不认这类单据")
    header = {field: doc.get(field) for field in _ORDER_HEADER_FIELDS[doctype] if doc.get(field) not in (None, "")}
    # 能清空的栏：页面显式传空字符串就是要清掉（第一期遗留：清空客户订单号存不掉）；没传的照旧不覆盖。
    header.update({field: "" for field in _CLEARABLE_HEADER_FIELDS if field in _ORDER_HEADER_FIELDS[doctype]
                   and field in doc and doc.get(field) == ""})
    if not header.get(ORDER_PARTY[doctype]):
        raise EntryRefused("先选" + ("客户" if doctype == "Sales Order" else "供应商"))
    rows = []
    for index, row in enumerate(doc.get("items") or [], 1):
        if not isinstance(row, Mapping) or not str(row.get("item_code") or "").strip():
            continue
        qty = _decimal(row.get("qty") or 0, f"第 {index} 行数量")
        rate = _decimal(row.get("rate") or 0, f"第 {index} 行单价")
        if qty <= 0 or rate < 0:
            raise EntryRefused(f"第 {index} 行数量要大于 0、单价不能小于 0")
        clean = {field: row.get(field) for field in _ORDER_ROW_FIELDS if row.get(field) not in (None, "")}
        clean.update(qty=float(qty), rate=float(rate))
        rows.append(clean)
    if not rows:
        raise EntryRefused("至少录一行货品")
    if len(rows) > 200:
        raise EntryRefused("一张单最多 200 行")
    return {**header, "items": rows}


async def find_by_key_prefix(erp, doctype: str, prefix: str) -> dict | None:
    rows = await erp.read_method_get("frappe.client.get_list", doctype=doctype,
                                     fields=json.dumps(["name", "bizhub_source_key", "docstatus"]),
                                     filters=json.dumps([["bizhub_source_key", "like", prefix + "%"]]),
                                     limit_page_length=2)
    if not isinstance(rows, list) or not rows:
        return None
    if len(rows) > 1:
        raise EntryRefused("同一个请求号对上了两张单，请刷新后核对")
    return await erp.get(doctype, rows[0]["name"], live=True)


def draft_summary(doc: Mapping[str, Any]) -> dict:
    return {"doctype": doc.get("doctype"), "name": doc.get("name"), "modified": doc.get("modified"),
            "docstatus": doc.get("docstatus"), "owner": doc.get("owner"),
            "grand_total": doc.get("grand_total"), "currency": doc.get("currency"),
            "lines": len(doc.get("items") or []), "source_key": doc.get("bizhub_source_key")}


async def save_order_draft(erp, *, company: str, doctype: str, doc: Mapping[str, Any], request_id: str = "",
                           name: str = "", expected_modified: str = "") -> dict:
    """首存带请求号建草稿（断网重发按请求号认回同一张）；之后带单号和版本整单更新。"""
    clean = _clean_order(doctype, doc)
    if not name:
        key = order_key(request_id, company, doctype, clean)
        prefix = key.rsplit(":", 1)[0] + ":"
        existing = await find_by_key_prefix(erp, doctype, prefix)
        if existing:
            return draft_summary(existing)
        payload = {**clean, "doctype": doctype, "company": company, "docstatus": 0, "bizhub_source_key": key}
        try:
            await erp.call("frappe.client.insert", doc=payload)
        except Exception:
            if not await find_by_key_prefix(erp, doctype, prefix):
                raise
        saved = await find_by_key_prefix(erp, doctype, prefix)
        if not saved:
            raise EntryRefused("草稿结果待核，请刷新后在“我的草稿”里核对")
        return draft_summary(saved)
    current = await erp.get(doctype, name, live=True)
    if current.get("doctype") != doctype or current.get("company") != company:
        raise EntryRefused("这张单不属于本公司")
    if int(current.get("docstatus") or 0) != 0:
        raise EntryRefused("这张单已入账或作废，不能再改")
    if expected_modified and str(current.get("modified")) != str(expected_modified):
        raise PermissionError("这张草稿刚被别人改过，请刷新后再改")
    if DISCARD_TAG in str(current.get("_user_tags") or ""):
        raise EntryRefused("这张草稿已丢弃")
    # 抬头只覆盖这次带来的栏：页面空栏不传、下单日期从不传（ERPNext 建单时取当天）。没带的照原样，否则必填栏被写空，
    # 第二次保存就被拒（空白机实测“Value missing: Date / Price List”，手机 1.2 秒自动存必撞）。
    merged = {**current, **{field: clean[field] for field in _ORDER_HEADER_FIELDS[doctype] if field in clean}}
    # 明细整组替换：同货品的行沿用原行（保留行号），其余新加；金额、合计由 ERPNext 保存时重算。
    old_rows = list(current.get("items") or [])
    rows = []
    for row in clean["items"]:
        match = next((old for old in old_rows if old.get("item_code") == row["item_code"]), None)
        if match:
            old_rows.remove(match)
            rows.append({**match, **row})
        else:
            rows.append({**row, "doctype": _ORDER_CHILD[doctype], "parentfield": "items"})
    merged["items"] = rows
    await erp.call("frappe.client.save", doc=merged)
    return draft_summary(await erp.get(doctype, name, live=True))


async def assign_draft(erp, *, doctype: str, name: str, assign_to: str, allowed: list[str]) -> dict:
    if assign_to not in allowed:
        raise EntryRefused("请选能入账的人")
    await erp.call("frappe.desk.form.assign_to.add", args={
        "assign_to": [assign_to], "doctype": doctype, "name": name, "description": "录入草稿待入账"})
    return {"status": "assigned", "assign_to": assign_to}


async def discard_draft(erp, *, doctype: str, name: str, actor: str) -> dict:
    """丢弃＝打“已弃用”标签＋时间线留一句；不物理删除（所有者 12-10）。"""
    if doctype not in (*ORDER_PARTY, *FULFILLMENT_TARGET.values()):
        raise EntryRefused("不认这类单据")
    current = await erp.get(doctype, name, live=True)
    if int(current.get("docstatus") or 0) != 0:
        raise EntryRefused("只有草稿能丢弃")
    if DISCARD_TAG in str(current.get("_user_tags") or ""):
        return {"status": "already_discarded"}
    await erp.call("frappe.desk.doctype.tag.tag.add_tag", tag=DISCARD_TAG, dt=doctype, dn=name)
    await erp.call("frappe.desk.form.utils.add_comment", reference_doctype=doctype, reference_name=name,
                   content=f"【已弃用】{actor} 在录入页丢弃了这张草稿", comment_email=actor, comment_by=actor)
    return {"status": "discarded"}


# —— 订单入账：预检＋查重 ——

async def _items_master(erp, codes: list[str]) -> dict[str, dict]:
    rows = await erp.read_method_get("frappe.client.get_list", doctype="Item",
                                     fields=json.dumps(["name", "item_name", "disabled", "is_stock_item", "stock_uom"]),
                                     filters=json.dumps([["name", "in", codes]]), limit_page_length=len(codes) + 1)
    return {row["name"]: row for row in rows or []} if isinstance(rows, list) else {}


async def order_preview(erp, *, company: str, doctype: str, name: str) -> dict:
    """主管预览：读整张草稿，逐条预检（核对 5.3），查疑似重复（核对 4.2），只读。"""
    if doctype not in ORDER_PARTY:
        raise EntryRefused("不认这类单据")
    doc = await erp.get(doctype, name, live=True)
    if doc.get("doctype") != doctype or doc.get("company") != company:
        raise EntryRefused("这张单不属于本公司")
    if int(doc.get("docstatus") or 0) != 0:
        raise EntryRefused("这张单已入账或作废")
    if DISCARD_TAG in str(doc.get("_user_tags") or ""):
        raise EntryRefused("这张草稿已丢弃")
    party_field = ORDER_PARTY[doctype]
    blockers: list[str] = []
    items = list(doc.get("items") or [])
    if not items:
        blockers.append("草稿里没有货品")
    masters = await _items_master(erp, sorted({str(row.get("item_code") or "") for row in items} - {""}))
    for index, row in enumerate(items, 1):
        code = row.get("item_code")
        item = masters.get(code)
        if not item:
            blockers.append(f"第 {index} 行货品「{code}」不存在")
            continue
        if int(item.get("disabled") or 0):
            blockers.append(f"第 {index} 行货品「{item.get('item_name') or code}」已停用")
        if not int(item.get("is_stock_item") or 0):
            blockers.append(f"第 {index} 行「{item.get('item_name') or code}」不是库存货品，请换成发货记库存用的那件")
        if Decimal(str(row.get("qty") or 0)) <= 0:
            blockers.append(f"第 {index} 行数量要大于 0")
        if Decimal(str(row.get("rate") or 0)) < 0:
            blockers.append(f"第 {index} 行单价不能小于 0")
        if row.get("uom") and row.get("uom") != item.get("stock_uom") and not Decimal(str(row.get("conversion_factor") or 0)):
            blockers.append(f"第 {index} 行单位「{row.get('uom')}」没有登记换算")
        if doctype == "Sales Order":
            if not row.get("warehouse"):
                blockers.append(f"第 {index} 行没写仓库")
            if not row.get("delivery_date"):
                blockers.append(f"第 {index} 行没写交期")
        elif not row.get("schedule_date"):
            blockers.append(f"第 {index} 行没写到货日期")
    if doctype == "Sales Order" and not doc.get("delivery_date"):
        blockers.append("没写交期")
    if doctype == "Purchase Order" and not doc.get("schedule_date"):
        blockers.append("没写到货日期")
    if settings.manual_entry_strip_taxes and (doc.get("taxes") or doc.get("taxes_and_charges")):
        blockers.append("本企业收入不拆税，草稿上不要带税表")
    meta = await erp.doctype_meta(doctype)
    for field in meta.get("fields") or []:
        if field.get("fieldname") == "payer_entity" and int(field.get("reqd") or 0) and not doc.get("payer_entity"):
            blockers.append("没选付款主体")
    warnings = await _duplicates(erp, doc, party_field)
    lines = [{"item_code": row.get("item_code"), "item_name": row.get("item_name"), "qty": row.get("qty"),
              "uom": row.get("uom"), "rate": row.get("rate"), "amount": row.get("amount"),
              "warehouse": row.get("warehouse")} for row in items]
    return {"status": "blocked" if blockers else "ready", "doctype": doctype, "name": name,
            "modified": doc.get("modified"), "owner": doc.get("owner"), "party": doc.get(party_field),
            "party_name": doc.get(f"{party_field}_name"), "transaction_date": doc.get("transaction_date"),
            "currency": doc.get("currency"), "grand_total": doc.get("grand_total"), "lines": lines,
            "blockers": blockers, "warnings": warnings}


async def _duplicates(erp, doc: Mapping[str, Any], party_field: str) -> list[str]:
    """同往来方近 3 天同金额或同货品数量、或同客户订单号的有效单：只提示（主管有全公司读权，员工端不查）。"""
    doctype = doc["doctype"]
    try:
        day = date.fromisoformat(str(doc.get("transaction_date") or date.today().isoformat()))
    except ValueError:
        day = date.today()
    rows = await erp.read_method_get(
        "frappe.client.get_list", doctype=doctype,
        fields=json.dumps(["name", "grand_total", "transaction_date", "docstatus", *(["po_no"] if doctype == "Sales Order" else [])]),
        filters=json.dumps([[party_field, "=", doc.get(party_field)], ["docstatus", "<", 2], ["name", "!=", doc["name"]],
                            ["transaction_date", "between", [(day - timedelta(days=_DUPLICATE_DAYS)).isoformat(),
                                                             (day + timedelta(days=_DUPLICATE_DAYS)).isoformat()]]]),
        limit_page_length=50)
    warnings = []
    mine = sorted((row.get("item_code"), str(Decimal(str(row.get("qty") or 0)).normalize())) for row in doc.get("items") or [])
    for row in rows if isinstance(rows, list) else []:
        state = "已入账" if row.get("docstatus") == 1 else "草稿"
        if doc.get("grand_total") and Decimal(str(row.get("grand_total") or 0)) == Decimal(str(doc["grand_total"])):
            warnings.append(f"{row['transaction_date']} 已有同往来方同金额的{state} {row['name']}")
            continue
        other = await erp.get(doctype, row["name"], live=True)
        theirs = sorted((r.get("item_code"), str(Decimal(str(r.get("qty") or 0)).normalize())) for r in other.get("items") or [])
        if theirs == mine:
            warnings.append(f"{row['transaction_date']} 已有同往来方同货品同数量的{state} {row['name']}")
    if doctype == "Sales Order" and doc.get("po_no"):
        same = await erp.read_method_get(
            "frappe.client.get_list", doctype=doctype, fields=json.dumps(["name"]),
            filters=json.dumps([["customer", "=", doc.get("customer")], ["po_no", "=", doc["po_no"]],
                                ["docstatus", "<", 2], ["name", "!=", doc["name"]]]), limit_page_length=5)
        for row in same if isinstance(same, list) else []:
            text = f"客户订单号 {doc['po_no']} 已记在 {row['name']}"
            if text not in warnings:
                warnings.insert(0, text)
    return warnings


async def order_apply(erp, *, preview: dict, user: str) -> dict:
    """把预览时读到的那一整张草稿交 ERPNext 提交（带当时的版本），再回读单号、合计、行数。"""
    doc = await erp.get(preview["doctype"], preview["name"], live=True)
    if str(doc.get("modified")) != str(preview["modified"]) or int(doc.get("docstatus") or 0) != 0:
        raise PermissionError("草稿在预览之后被改过，请重新预览")
    grant = await erp.read_method_get("frappe.client.has_permission", doctype=preview["doctype"],
                                      docname=preview["name"], perm_type="submit")
    if not (isinstance(grant, dict) and grant.get("has_permission")):
        raise PermissionError("这个账号没有这类单据的入账权限")
    await erp.call("frappe.client.submit", doc=doc)
    after = await erp.get(preview["doctype"], preview["name"], live=True)
    same = (int(after.get("docstatus") or 0) == 1 and len(after.get("items") or []) == len(preview["lines"])
            and Decimal(str(after.get("grand_total") or 0)) == Decimal(str(preview["grand_total"] or 0)))
    try:
        await erp.call("frappe.desk.form.assign_to.close", doctype=preview["doctype"], name=preview["name"], assign_to=user)
    except Exception:  # 派单只当通知铃铛用，关不掉不影响入账
        pass
    return {"status": "recorded" if same else "needs_review", "doctype": preview["doctype"], "name": preview["name"],
            "grand_total": after.get("grand_total"),
            "message": "" if same else "已提交，但合计或行数和预览不同，请打开单据核对"}


# —— 发货、收货 ——

def movement_from_draft(action, draft: Mapping[str, Any]) -> dict:
    """主管核对用：从员工存的草稿还原“原单、凭证号、所选行和数量”，交负责方重新映射比对。"""
    receipt = action.target == "Purchase Receipt"
    parent_field = "purchase_order" if receipt else "against_sales_order"
    rows = list(draft.get("items") or [])
    originals = {row.get(parent_field) for row in rows}
    if not rows or len(originals) != 1 or None in originals or "" in originals:
        raise EntryRefused("这张草稿要只对应一张原单")
    if receipt:
        voucher = str(draft.get("supplier_delivery_note") or "").strip()
    else:
        # 发货单没有“备注”栏，录入存草稿时凭证号放在它自带的“说明”栏（见 trade_core native_fulfillment.save_draft）。
        match = re.fullmatch(r"凭证 (.+)", str(draft.get("instructions") or "").strip())
        voucher = match.group(1).strip() if match else ""
    if not voucher:
        raise EntryRefused("这张草稿没有凭证号，请员工重新存")
    lines = []
    for row in rows:
        line = {"line": row.get(action.link), "qty": str(row.get("qty") or 0)}
        for field in ("warehouse", "batch_no"):
            if row.get(field):
                line[field] = row[field]
        if receipt and Decimal(str(row.get("rejected_qty") or 0)):
            line.update(rejected_qty=str(row["rejected_qty"]), rejected_warehouse=row.get("rejected_warehouse"))
        if row.get("serial_no"):
            line["serial_nos"] = str(row["serial_no"]).split()
        lines.append(line)
    return {"record_type": action.record_type, "original": originals.pop(), "voucher": voucher, "lines": lines}


# —— 手机扫码办事（第四期 4.1，所有者 12-18 拍板题 3A） ——
# 为什么这样做（施工图 PHASE345-EXECUTION-SPEC 4.1）：
# - 只办移库、报工、质检三件，全用 ERPNext 官方单据（库存单的物料转移、工序卡的时间记录、质检单），本人账本会话写，
#   能不能建、能不能提交由 ERPNext 角色权限判。
# - 直提只在“企业开了扫码直提”且“本人在账本有这类单的提交权”两样都成立时才做，页面先出大字核对条、人点确认才交；
#   缺一样就存草稿，可指派给仓管或主管（不推所有者）。购销订单和收付款四种不走这里，照旧只存草稿。
# - 防重：库存单、质检单用现成的来源键 ``page:scan:<请求号>:<摘要>``（和录入页同一把键的写法，断线重发认回同一张）；
#   工序卡没有来源键，也不为它加自定义字段，按“同员工＋同起止时间＋同完成数”认已记，官方自带的时间重叠校验兜底。
# - 移库提交前再读一次来源仓这批的余量，不够就不交；真正防并发抢扣的是 ERPNext 提交时自己的负库存校验。
SCAN_SCENES = (
    {"key": "transfer", "label": "移库", "doctype": "Stock Entry"},
    {"key": "job_card", "label": "报工", "doctype": "Job Card"},
    {"key": "quality", "label": "质检", "doctype": "Quality Inspection"},
)
_SCAN_KEY_PREFIX = "page:scan:"
# 扫到的不是货品条码、序列号、批次、仓库时，按单号认这几类单据（报工扫工单或工序卡，质检扫参考单）。
_SCAN_DOCUMENTS = ("Job Card", "Work Order", "Purchase Receipt", "Stock Entry", "Delivery Note")
# 质检单能挂的参考单和对应的检验类型（官方 Quality Inspection 的 reference_type 选项里本页用到的几种）。
QI_REFERENCES = {"Purchase Receipt": "Incoming", "Delivery Note": "Outgoing", "Stock Entry": "In Process",
                 "Job Card": "In Process"}
_ITEM_SCAN_FIELDS = ("name", "item_name", "stock_uom", "has_batch_no", "has_serial_no", "disabled",
                     "quality_inspection_template", "inspection_required_before_purchase",
                     "inspection_required_before_delivery")


def scan_direct_submit(profile_pack: Mapping[str, Any] | None) -> bool:
    """企业开没开扫码直提：站点环境写了就以它为准，否则看企业配置 scanDirectSubmit，都没写就是关。"""
    if settings.scan_direct_submit_override is not None:
        return bool(settings.scan_direct_submit_override)
    return isinstance(profile_pack, Mapping) and profile_pack.get("scanDirectSubmit") is True


async def can_submit(erp, doctype: str, name: str = "") -> bool:
    grant = await erp.read_method_get("frappe.client.has_permission", doctype=doctype, docname=name, perm_type="submit")
    return bool(isinstance(grant, dict) and grant.get("has_permission"))


async def _list(erp, doctype: str, fields: tuple[str, ...], filters: list, *, limit: int = 20, order_by: str = "") -> list:
    rows = await erp.read_method_get("frappe.client.get_list", doctype=doctype, fields=json.dumps(list(fields)),
                                     filters=json.dumps(filters), limit_page_length=limit,
                                     **({"order_by": order_by} if order_by else {}))
    return rows if isinstance(rows, list) else []


async def my_employee(erp, user: str) -> dict | None:
    rows = await _list(erp, "Employee", ("name", "employee_name"), [["user_id", "=", user], ["status", "=", "Active"]], limit=2)
    return rows[0] if len(rows) == 1 else None


async def _scan_item(erp, item_code: str) -> dict:
    rows = await _list(erp, "Item", _ITEM_SCAN_FIELDS, [["name", "=", item_code]], limit=1)
    if not rows:
        raise EntryRefused(f"没有货品「{item_code}」")
    return rows[0]


async def item_stock(erp, *, company: str, item_code: str, batch_no: str = "") -> list[dict]:
    """这件货（这一批）在各仓现在有多少：按批次管的读账本自带“可用批次”报表（视图目录 entry.workbench 的
    scan_batches 登记，总管照同一份取），不按批次的读库存结存。只列不为零的仓。"""
    if batch_no:
        filters = {"company": company, "to_date": date.today().isoformat(), "item_code": item_code, "batch_no": batch_no}
        report = await erp.read_method_get("frappe.desk.query_report.run", report_name="Available Batch Report",
                                           filters=json.dumps(filters))
        rows = report.get("result") if isinstance(report, Mapping) else None
        return [{"warehouse": row.get("warehouse"), "qty": float(row.get("balance_qty") or 0), "batch_no": row.get("batch_no")}
                for row in rows or [] if isinstance(row, Mapping) and row.get("warehouse") and float(row.get("balance_qty") or 0)]
    rows = await _list(erp, "Bin", ("warehouse", "actual_qty"), [["item_code", "=", item_code], ["actual_qty", "!=", 0]],
                       limit=200, order_by="warehouse asc")
    return [{"warehouse": row.get("warehouse"), "qty": float(row.get("actual_qty") or 0)} for row in rows]


async def _available(erp, *, item_code: str, batch_no: str, warehouse: str) -> Decimal:
    if batch_no:
        qty = await erp.read_method_get("erpnext.stock.doctype.batch.batch.get_batch_qty", batch_no=batch_no,
                                        warehouse=warehouse, item_code=item_code)
        return _decimal(qty or 0, "批次余量")
    rows = await _list(erp, "Bin", ("actual_qty",), [["item_code", "=", item_code], ["warehouse", "=", warehouse]], limit=1)
    return _decimal(rows[0].get("actual_qty") or 0, "库存余量") if rows else Decimal(0)


async def scan_lookup(erp, *, company: str, code: str) -> dict:
    """业务码解析：先问官方 scan_barcode（依次认货品条码、序列号、批次、仓库），不认就按单号认几类单据。只读。"""
    code = str(code or "").strip()
    if not code:
        raise EntryRefused("没扫到内容")
    hit = await erp.read_method_get("erpnext.stock.utils.scan_barcode", search_value=code)
    hit = dict(hit) if isinstance(hit, Mapping) else {}
    if hit.get("item_code"):
        item = await _scan_item(erp, str(hit["item_code"]))
        batch = str(hit.get("batch_no") or "")
        return {"kind": "batch" if batch else "serial" if hit.get("serial_no") else "item", "code": code,
                "item_code": item["name"], "item_name": item.get("item_name"), "uom": item.get("stock_uom"),
                "batch_no": batch, "serial_no": hit.get("serial_no") or "", "has_batch_no": bool(item.get("has_batch_no")),
                "stock": await item_stock(erp, company=company, item_code=item["name"], batch_no=batch)}
    if hit.get("warehouse"):
        return {"kind": "warehouse", "code": code, "warehouse": hit["warehouse"]}
    for doctype in _SCAN_DOCUMENTS:
        fields = {"Job Card": ("name", "work_order", "operation", "production_item", "for_quantity", "total_completed_qty",
                               "status", "docstatus", "company"),
                  "Work Order": ("name", "production_item", "item_name", "qty", "produced_qty", "status", "docstatus", "company")
                  }.get(doctype, ("name", "docstatus", "company"))
        rows = await _list(erp, doctype, fields, [["name", "=", code]], limit=1)
        if rows and rows[0].get("company") == company:
            found = {"kind": "document", "code": code, "doctype": doctype, **rows[0]}
            if doctype == "Work Order":
                found["job_cards"] = await _list(
                    erp, "Job Card", ("name", "operation", "for_quantity", "total_completed_qty", "status"),
                    [["work_order", "=", code], ["docstatus", "=", 0]], limit=50, order_by="sequence_id asc, name asc")
            return found
    raise EntryRefused(f"认不出「{code[:40]}」：不是货品条码、序列号、批次、仓库，也不是工单、工序卡或收发货单号")


def _scan_doc_summary(doc: Mapping[str, Any]) -> dict:
    return {"doctype": doc.get("doctype"), "name": doc.get("name"), "docstatus": doc.get("docstatus"),
            "modified": doc.get("modified"), "owner": doc.get("owner"), "source_key": doc.get("bizhub_source_key")}


async def _keyed_draft(erp, doctype: str, key: str, payload: Mapping[str, Any]) -> dict:
    """按来源键建草稿：同一请求号已建过就认回那张（内容不同就拒，免得一个请求号挂两件事）。"""
    prefix = key.rsplit(":", 1)[0] + ":"
    existing = await find_by_key_prefix(erp, doctype, prefix)
    if existing:
        if existing.get("bizhub_source_key") != key:
            raise EntryRefused("这个请求号已经办过另一件，请刷新页面后重扫")
        return existing
    try:
        await erp.call("frappe.client.insert", doc={**payload, "doctype": doctype, "docstatus": 0, "bizhub_source_key": key})
    except Exception:
        if not await find_by_key_prefix(erp, doctype, prefix):
            raise
    saved = await find_by_key_prefix(erp, doctype, prefix)
    if not saved:
        raise EntryRefused("草稿结果待核，请稍后在电脑端核对")
    return saved


async def existing_scan(erp, doctype: str, request_id: str) -> dict | None:
    """断线重发：这个请求号已经建过单就直接认回（不再比预览，因为移库提交后余量本来就变了）。"""
    prefix = _request_key(_SCAN_KEY_PREFIX, request_id, "").rsplit(":", 1)[0] + ":"
    return await find_by_key_prefix(erp, doctype, prefix)


# 移库

async def transfer_preview(erp, *, company: str, item_code: str, batch_no: str, source: str, target: str, qty: Any) -> dict:
    amount = _decimal(qty, "数量")
    if amount <= 0:
        raise EntryRefused("数量要大于 0")
    if not source or not target or source == target:
        raise EntryRefused("来源仓和目的仓要选两个不同的仓")
    item = await _scan_item(erp, item_code)
    if int(item.get("disabled") or 0):
        raise EntryRefused(f"货品「{item.get('item_name') or item_code}」已停用")
    if int(item.get("has_serial_no") or 0):
        raise EntryRefused("按序列号管的货请在电脑端移库")
    if int(item.get("has_batch_no") or 0) and not batch_no:
        raise EntryRefused("这件货按批次管，请先扫批次")
    stores = await _list(erp, "Warehouse", ("name",), [["name", "in", [source, target]], ["company", "=", company],
                                                       ["is_group", "=", 0], ["disabled", "=", 0]], limit=3)
    if {row.get("name") for row in stores} != {source, target}:
        raise EntryRefused("来源仓或目的仓不是本公司在用的仓库")
    available = await _available(erp, item_code=item_code, batch_no=batch_no, warehouse=source)
    blockers = [f"来源仓这{'批' if batch_no else '件货'}只有 {available.normalize():f}，不够移 {amount.normalize():f}"] if amount > available else []
    return {"item_code": item_code, "item_name": item.get("item_name"), "uom": item.get("stock_uom"), "batch_no": batch_no,
            "source": source, "target": target, "qty": f"{amount.normalize():f}", "available": f"{available.normalize():f}",
            "blockers": blockers}


async def transfer_apply(erp, *, company: str, preview: Mapping[str, Any], request_id: str, user: str, submit: bool) -> dict:
    content = [company, "transfer", preview["item_code"], preview["batch_no"], preview["source"], preview["target"], preview["qty"]]
    key = _request_key(_SCAN_KEY_PREFIX, request_id, content)
    row = {"item_code": preview["item_code"], "qty": float(Decimal(preview["qty"])), "s_warehouse": preview["source"],
           "t_warehouse": preview["target"],
           **({"batch_no": preview["batch_no"], "use_serial_batch_fields": 1} if preview["batch_no"] else {})}
    draft = await _keyed_draft(erp, "Stock Entry", key, {
        "company": company, "stock_entry_type": "Material Transfer", "purpose": "Material Transfer",
        "from_warehouse": preview["source"], "to_warehouse": preview["target"], "items": [row],
        "remarks": f"手机扫码移库（{user}）"})
    return await _maybe_submit(erp, draft, submit=submit, recheck=lambda: _transfer_recheck(erp, preview))


async def _transfer_recheck(erp, preview: Mapping[str, Any]) -> None:
    available = await _available(erp, item_code=preview["item_code"], batch_no=preview["batch_no"], warehouse=preview["source"])
    if Decimal(preview["qty"]) > available:
        raise EntryRefused(f"来源仓现在只剩 {available.normalize():f}，草稿已存，请核对后再提交")


async def _maybe_submit(erp, draft: Mapping[str, Any], *, submit: bool, recheck=None) -> dict:
    doctype, name = str(draft["doctype"]), str(draft["name"])
    status = int(draft.get("docstatus") or 0)
    if status == 1:
        return {"status": "recorded", **_scan_doc_summary(draft)}
    if status == 2:
        raise EntryRefused("这张单已作废，请刷新后重扫")
    if not submit:
        return {"status": "draft", **_scan_doc_summary(draft)}
    if not await can_submit(erp, doctype, name):
        return {"status": "draft", "reason": "这个账号没有这类单的提交权，已存草稿", **_scan_doc_summary(draft)}
    if recheck is not None:
        await recheck()
    current = await erp.get(doctype, name, live=True)
    await erp.call("frappe.client.submit", doc=current)
    after = await erp.get(doctype, name, live=True)
    return {"status": "recorded" if int(after.get("docstatus") or 0) == 1 else "needs_review", **_scan_doc_summary(after)}


# 报工

def _moment(value: Any, label: str) -> str:
    from datetime import datetime

    try:
        parsed = datetime.fromisoformat(str(value or "").strip().replace("T", " "))
    except ValueError as exc:
        raise EntryRefused(f"{label}格式不对") from exc
    return parsed.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _same_log(row: Mapping[str, Any], log: Mapping[str, Any]) -> bool:
    return (row.get("employee") == log["employee"] and str(row.get("from_time") or "")[:19] == log["from_time"]
            and str(row.get("to_time") or "")[:19] == log["to_time"]
            and Decimal(str(row.get("completed_qty") or 0)) == Decimal(str(log["completed_qty"])))


async def job_card_preview(erp, *, company: str, job_card: str, employee: str, from_time: Any, to_time: Any,
                           completed_qty: Any, loss_qty: Any = 0, finish: bool = False) -> dict:
    doc = await erp.get("Job Card", job_card, live=True)
    if doc.get("company") != company:
        raise EntryRefused("这张工序卡不属于本公司")
    if not employee:
        raise EntryRefused("先选报工的人")
    start, end = _moment(from_time, "开始时间"), _moment(to_time, "结束时间")
    if start >= end:
        raise EntryRefused("结束时间要晚于开始时间")
    done, loss = _decimal(completed_qty or 0, "完成数"), _decimal(loss_qty or 0, "损耗数")
    if done < 0 or loss < 0:
        raise EntryRefused("完成数和损耗数不能小于 0")
    log = {"employee": employee, "from_time": start, "to_time": end, "completed_qty": f"{done.normalize():f}"}
    already = any(_same_log(row, log) for row in doc.get("time_logs") or [])
    if int(doc.get("docstatus") or 0) != 0 and not (already and int(doc.get("docstatus") or 0) == 1):
        raise EntryRefused("这张工序卡已完工提交或作废，不能再报工")
    planned = Decimal(str(doc.get("for_quantity") or 0))
    so_far = Decimal(str(doc.get("total_completed_qty") or 0))
    blockers = [f"完成数加损耗超过这道工序还没做的 {(planned - so_far).normalize():f}"] if planned and done + loss > planned - so_far else []
    return {"job_card": job_card, "work_order": doc.get("work_order"), "operation": doc.get("operation"),
            "production_item": doc.get("production_item"), "for_quantity": str(planned), "total_completed_qty": str(so_far),
            "log": log, "loss_qty": f"{loss.normalize():f}", "finish": bool(finish),
            "already": already, "blockers": [] if already else blockers}


async def job_card_apply(erp, *, preview: Mapping[str, Any], user: str, submit: bool) -> dict:
    name, log = str(preview["job_card"]), preview["log"]
    doc = await erp.get("Job Card", name, live=True)
    if int(doc.get("docstatus") or 0) == 1:
        return {"status": "recorded", **_scan_doc_summary(doc)}
    if not any(_same_log(row, log) for row in doc.get("time_logs") or []):
        rows = list(doc.get("time_logs") or [])
        rows.append({**log, "completed_qty": float(Decimal(log["completed_qty"])), "doctype": "Job Card Time Log",
                     "parentfield": "time_logs"})
        changed = {**doc, "time_logs": rows}
        if Decimal(preview["loss_qty"]):
            changed["remarks"] = "\n".join(filter(None, [str(doc.get("remarks") or "").strip(),
                                                         f"{log['to_time'][:16]} {user} 手机报损耗 {preview['loss_qty']}"]))
        try:
            await erp.call("frappe.client.save", doc=changed)
        except Exception:
            again = await erp.get("Job Card", name, live=True)  # 重发和先到的那次撞版本：已记上就当这次办成
            if not any(_same_log(row, log) for row in again.get("time_logs") or []):
                raise
    saved = await erp.get("Job Card", name, live=True)
    if not any(_same_log(row, log) for row in saved.get("time_logs") or []):
        raise EntryRefused("报工结果待核，请在电脑端打开工序卡核对")
    if not preview.get("finish"):
        return {"status": "logged", **_scan_doc_summary(saved)}
    result = await _maybe_submit(erp, saved, submit=submit)
    return {**result, "status": "logged" if result["status"] == "draft" else result["status"]}


# 质检

async def quality_preview(erp, *, company: str, reference_type: str, reference_name: str, item_code: str,
                          batch_no: str = "", sample_size: Any = 1, status: str = "Accepted",
                          readings: list | None = None, remarks: str = "") -> dict:
    if reference_type not in QI_REFERENCES:
        raise EntryRefused("质检只挂收货单、发货单、库存单或工序卡")
    if status not in ("Accepted", "Rejected"):
        raise EntryRefused("判定只能是合格或不合格")
    size = _decimal(sample_size or 0, "抽样数")
    if size <= 0:
        raise EntryRefused("抽样数要大于 0")
    ref = await erp.get(reference_type, reference_name, live=True)
    if ref.get("company") != company:
        raise EntryRefused("参考单不属于本公司")
    if int(ref.get("docstatus") or 0) == 2:
        raise EntryRefused("参考单已作废")
    codes = {ref.get("production_item")} if reference_type == "Job Card" else {row.get("item_code") for row in ref.get("items") or []}
    if item_code not in codes:
        raise EntryRefused(f"参考单 {reference_name} 里没有这件货")
    item = await _scan_item(erp, item_code)
    template = str(item.get("quality_inspection_template") or "")
    params = []
    if template:
        tpl = await erp.get("Quality Inspection Template", template)
        params = [{"specification": row.get("specification"), "numeric": int(row.get("numeric") or 0),
                   "value": row.get("value"), "min_value": row.get("min_value"), "max_value": row.get("max_value")}
                  for row in tpl.get("item_quality_inspection_parameter") or []]
    known = {row["specification"] for row in params}
    clean_readings = []
    for row in readings or []:
        if not isinstance(row, Mapping) or row.get("specification") not in known:
            continue
        clean_readings.append({"specification": row["specification"], "value": str(row.get("value") or "")[:140],
                               "status": "Rejected" if row.get("status") == "Rejected" else "Accepted"})
    label = {"Purchase Receipt": "收货单", "Delivery Note": "发货单", "Stock Entry": "库存单", "Job Card": "工序卡"}[reference_type]
    if int(ref.get("docstatus") or 0) == 1:
        impact = f"{label} {reference_name} 已提交，这张质检单只留检验记录，不改原单。"
    elif status == "Rejected":
        impact = f"{label} {reference_name} 还是草稿；这张判不合格的质检单提交后，按库存设置原单提交会被拦下或提示。"
    else:
        impact = f"{label} {reference_name} 还是草稿；这张合格质检单提交后，原单照常提交。"
    return {"reference_type": reference_type, "reference_name": reference_name, "inspection_type": QI_REFERENCES[reference_type],
            "item_code": item_code, "item_name": item.get("item_name"), "batch_no": batch_no, "sample_size": f"{size.normalize():f}",
            "status": status, "template": template, "parameters": params, "readings": clean_readings,
            "remarks": str(remarks or "")[:500], "impact": impact, "blockers": []}


async def quality_apply(erp, *, company: str, preview: Mapping[str, Any], request_id: str, user: str, submit: bool) -> dict:
    content = [company, "quality", preview["reference_type"], preview["reference_name"], preview["item_code"],
               preview["batch_no"], preview["sample_size"], preview["status"], preview["readings"]]
    key = _request_key(_SCAN_KEY_PREFIX, request_id, content)
    numeric = {row["specification"]: row["numeric"] for row in preview["parameters"]}
    payload: dict[str, Any] = {
        "company": company, "report_date": date.today().isoformat(), "inspection_type": preview["inspection_type"],
        "reference_type": preview["reference_type"], "reference_name": preview["reference_name"],
        "item_code": preview["item_code"], "sample_size": float(Decimal(preview["sample_size"])), "inspected_by": user,
        "status": preview["status"], "manual_inspection": 1, "remarks": preview["remarks"] or f"手机扫码质检（{user}）"}
    if preview["batch_no"]:
        payload["batch_no"] = preview["batch_no"]
    if preview["template"]:
        payload["quality_inspection_template"] = preview["template"]
    if preview["readings"]:
        payload["readings"] = [{"specification": row["specification"], "numeric": numeric.get(row["specification"], 0),
                                ("reading_1" if numeric.get(row["specification"]) else "reading_value"): row["value"],
                                "status": row["status"], "manual_inspection": 1} for row in preview["readings"]]
    draft = await _keyed_draft(erp, "Quality Inspection", key, payload)
    return await _maybe_submit(erp, draft, submit=submit)
