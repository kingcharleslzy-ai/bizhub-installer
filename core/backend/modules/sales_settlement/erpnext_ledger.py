"""销售的钱只记 ERPNext；复用采购的来源身份、一次请求、作废重开和收款末尾重挂。"""
from __future__ import annotations

import hashlib
import json
import logging
from contextlib import asynccontextmanager
from dataclasses import dataclass, field, replace
from datetime import date
from decimal import Decimal
from typing import Any, Mapping
from backend.kernel.runtime.public import DocumentKernelError

from backend.modules.platform.operations.public import (
    ErpClient as ErpClient,
    LedgerUnavailable as LedgerUnavailable,
    erpnext_token as erpnext_token,
    LedgerError as LedgerError,
    _server_message as _server_message,
    _TRANSIENT_STATUS as _TRANSIENT_STATUS,
    digest as digest,
    base_key as base_key,
    identity_of as raw_identity_of,
    legacy_row_of,
    source_key_patterns,
    entity_dimension as entity_dimension,
    entity_of as entity_of,
    PAYMENT_MODE_NAMES as PAYMENT_MODE_NAMES,
    payment_mode_code as payment_mode_code,
    require_enabled_payment_mode as require_enabled_payment_mode,
)

logger = logging.getLogger(__name__)

FORMAL_PREFIX = "bos"
LEGACY_LINE_PREFIX = "bizhub:sales_orders:"
LEGACY_PAYMENT_PREFIX = "bizhub:sales_payments:"
UNSPECIFIED_ENTITY = "未指明主体"
_ZERO = Decimal("0.00")


def _source_identity(row: Mapping[str, Any]) -> str:
    return identity_of(row.get("bizhub_source_key") or "")


def _yuan(value) -> str:
    return f"{Decimal(str(value)):,.2f}"


class SalesAllocationConflict(DocumentKernelError, LedgerError):
    """只核对，不拆款；沿现成的复核出口交还模型或值班台。"""

    def __init__(self, payment, amount, target, remaining, requested):
        facts={"payment_ref":payment,"payment_amount":str(amount),"sales_line_ref":target,
            "remaining_receivable":str(remaining),"requested_amount":str(requested)}
        # 给人看的这句不带单据身份（身份在 refs 里，给模型、值班台和日志）。
        detail=(f"这笔收款 {_yuan(amount)}；要挂的那张销售单还欠 {_yuan(remaining)}，这次要挂 {_yuan(requested)}。"
            "没写入。可以挂满、其余留作预收，或改挂别的单后重新预览。")
        super().__init__("review_required",detail,refs=(facts,),risk_code="numeric_closure_failed")
        self.observed_value=facts
        self.field="allocations"


# ------------------------------------------------------------------ 配置和连接


@dataclass(frozen=True)
class LedgerConfig:
    base_url: str
    site: str
    token: str = field(repr=False)
    company: str
    income_account: str
    bank_account: str
    marker: str
    tax_account: str = ""


def ledger_config() -> LedgerConfig:
    import os

    values = {key: os.environ.get("ERPNEXT_SALES_" + key, "").strip()
              for key in ("BASE_URL", "SITE", "API_TOKEN", "COMPANY", "MARKER")}
    values["API_TOKEN"] = erpnext_token(values["API_TOKEN"])
    if not all(values.values()):
        raise LedgerUnavailable("销售应收账本没配置：ERPNEXT_SALES_BASE_URL／SITE／API_TOKEN／COMPANY／MARKER")
    return LedgerConfig(values["BASE_URL"].rstrip("/"), values["SITE"], values["API_TOKEN"], values["COMPANY"],
                        os.environ.get("ERPNEXT_SALES_INCOME_ACCOUNT", "").strip(),
                        os.environ.get("ERPNEXT_SALES_BANK_ACCOUNT", "").strip(), values["MARKER"],
                        tax_account=os.environ.get("ERPNEXT_SALES_TAX_ACCOUNT", "").strip())


# ------------------------------------------------------------------ 来源键


def line_identity(doc_type: str, source_kind: str, source_ref: str, line_key: str) -> str:
    """销售行身份 = 通用单据行引用，按单据的来源定（同一来源同类单据只有一张有效单；本地回滚后单据号被复用也认不错）。"""

    from backend.kernel.runtime.public import source_line_ref

    return source_line_ref(doc_type, source_kind, source_ref, line_key)


async def require_distinct_customer_receipt(db, *, customer: str, party_id: int, amount: Any, day: date, window_days: int,
                                            source_message_ids: Any, source_message_id: int) -> None:
    """没流水号的客户收款：走收付款共用查重，同客户同金额、前后 ``window_days`` 天已有收款（这次引用的来源消息记下的除外）
    就先停下交值班台。"""

    from backend.modules.platform.operations.public import require_distinct_payment

    ledger = Ledger.open()
    try:
        await require_distinct_payment(db, ledger.erp, payment_type="Receive", party_type="Customer", party=customer,
                                       party_id=party_id, amount=amount, day=day, window_days=window_days,
                                       own_source_messages={int(value) for value in source_message_ids},
                                       record_type="sales_payment", source_message_id=source_message_id)
    finally:
        await ledger.close()


def payment_identity(source_kind: str, source_ref: str) -> str:
    from backend.kernel.runtime.public import source_document_ref

    return source_document_ref("sales_payment", source_kind, source_ref)


_LEGACY_TABLES = (("orders", "sales_orders"), ("payments", "sales_payments"),
                  ("tax_invoices", "tax_invoices"), ("bank", "bank_transactions"))
# 整库搬迁按老行写、销售账本按老行认回的表：上面几张，加上按消息一条一张写的下单群订单（``wechat_messages``，
# 见 :func:`.plan_orders.source_order_identity`）。
_MIGRATED_ROW_TABLES = frozenset({table for _kind, table in _LEGACY_TABLES} | {"wechat_messages"})


def identity_of(source_key: str) -> str:
    """销售单据的身份：老写法 ``bizhub:sales:<类>:<号>`` 和整库搬迁写的 ``opening:<老表>[_receivable…]:<号>``
    都认回同一条老行引用，按老行查单两种都查得到。"""
    from backend.kernel.runtime.public import legacy_row_ref

    if (legacy := legacy_row_of(source_key)) is not None and legacy[0] in _MIGRATED_ROW_TABLES:
        return legacy_row_ref(*legacy)
    identity = raw_identity_of(source_key)
    for kind, table in _LEGACY_TABLES:
        prefix = f"bizhub:sales:{kind}:"
        if identity.startswith(prefix):
            return legacy_row_ref(table, int(identity[len(prefix):]))
    return identity


def source_identity(identity: str) -> str:
    for table, kind in (("sales_orders", "orders"), ("sales_payments", "payments"),
                        ("tax_invoices", "tax_invoices"), ("bank_transactions", "bank")):
        if identity.startswith(f"bizhub:{table}:"):
            return f"bizhub:sales:{kind}:{identity.rsplit(':', 1)[1]}"
    return identity


def item_code(item_name: str, unit: str) -> tuple[str, str]:
    # 和销售照抄货品编码相同，已有货品不再建第二套。
    from backend.modules.platform.operations.public import fingerprint
    name = " ".join(str(item_name or "未标货品").split())
    return "BH-S-" + fingerprint({"name": name, "uom": unit, "is_stock_item": True}), name


@dataclass(frozen=True)
class Payment:
    customer: str
    amount: Decimal
    posting_date: date
    entity: str = UNSPECIFIED_ENTITY
    reference_no: str = ""
    allocations: Mapping[str, Decimal] = field(default_factory=dict)
    route: str = ""
    basis: str = ""
    payment_method: str = "unknown"   # 本地口径：认不出、没给都记 unknown，写账本时留空
    remarks: str = ""          # 咱们单据上的备注，写进它自带的 remarks；不进内容摘要
    mode_name: str = ""        # 只读回：账本上原样写着的付款方式名（空＝留空）；不进内容摘要

    def content(self) -> dict[str, Any]:
        from backend.kernel.runtime.public import record_canonical
        return {"customer": self.customer, "amount": record_canonical("number",self.amount), "posting": self.posting_date.isoformat(),
                "entity": self.entity, "reference_no": self.reference_no, "payment_method": self.payment_method,
                "refs": sorted((key, record_canonical("number",value)) for key, value in self.allocations.items() if value)}


@dataclass(frozen=True)
class LedgerRef:
    doctype: str
    name: str
    source_key: str
    identity: str

    def to_json(self) -> list[str]:
        return [self.doctype, self.name, self.source_key, self.identity]


# ------------------------------------------------------------------ 账本


class Ledger:
    def __init__(self, client: ErpClient, config: LedgerConfig):
        self.erp = client
        self.config = config
        self._accounts: dict[str, str] | None = None
        self._masters: dict[str, set[str]] = {}
        # “一件事一次请求”：together() 里各操作的动作先攒着，出来时一次交给口子。
        self._pending: list[dict[str, Any]] | None = None
        self._planned_links: dict[str, dict[str, Decimal]] = {}   # 本次一起办里排过挂接动作的收款单 → 办完后挂在哪几张、各多少
        self._ref_identity: dict[str, str] = {}             # 本次新单的引用名 → 销售行身份
        self._refs = 0
        self._created: dict[str, str] = {}

    @classmethod
    def open(cls) -> "Ledger":
        config = ledger_config()
        return cls(ErpClient(config), config)

    async def close(self) -> None:
        await self.erp.close()

    async def _read_index(self, doctype: str, **kwargs: Any) -> dict[Any, list[dict[str, Any]]] | None:
        """只读范围里走共用的账本只读副本（分好组的结果）；不在只读范围或连接不支持时返回 None，照旧逐个问。"""
        reader = getattr(self.erp, "read_index", None)
        return await reader(doctype, **kwargs) if reader is not None else None

    # ---------------------------------------------------------- 科目和主数据（往来方、物料仍归咱们写，这里照抄过去）

    async def accounts(self) -> dict[str, str]:
        if self._accounts is None:
            company = await self.erp.get("Company", self.config.company)
            self._accounts = {
                "receivable": company.get("default_receivable_account") or "",
                "bank": self.config.bank_account or company.get("default_bank_account") or "",
                "income": self.config.income_account or company.get("default_income_account") or "",
            }
        return self._accounts

    async def _have(self, doctype: str, name: str) -> bool:
        known = self._masters.setdefault(doctype, set())
        if name in known:
            return True
        if await self.erp.list(doctype, fields=["name"], filters=[["name", "=", name]]):
            known.add(name)
            return True
        return False

    async def _first_leaf_group(self, doctype: str) -> str:
        return (await self.erp.list(doctype, fields=["name"], filters=[["is_group", "=", 0]]))[0]["name"]

    async def _new_customer_placement(self) -> tuple[str, str]:
        """新客户放哪个客户组、哪个区域：用销售设置里的默认客户组、默认区域（原生），没填才照旧取第一个叶子。
        客户组也表示客户的结算口径（如按验收定价），不能让新客户按排序落进别的组。"""
        async def default(field: str) -> str:
            return await self.erp.read_method("frappe.client.get_single_value", doctype="Selling Settings", field=field)

        return (await default("customer_group") or await self._first_leaf_group("Customer Group"),
                await default("territory") or await self._first_leaf_group("Territory"))

    # ---------------------------------------------------------- 认单

    async def customer_merge_actions(self, source: str, target: str) -> list[dict[str, Any]]:
        if source == target or not await self._have("Customer", source) or await self._have("Customer", target):
            return []
        return await self._ensure_actions(customer=target)

    async def merge_customer(self, source: str, target: str) -> None:
        """与采购供应商相同：原生改名并合并连凭据一起迁移，外部不可逆写由合并入口最后调用。"""
        if source==target or not await self._have("Customer",source):
            return
        from backend.kernel.runtime.public import is_preview_only
        actions = await self.customer_merge_actions(source, target)
        await self._run(actions)
        if is_preview_only():
            return
        marker=await self.erp.get("Payer Entity",self.config.marker)
        if marker.get("name")!=self.config.marker: raise LedgerError("销售站点标记不可读，停止")
        await self.erp.call("frappe.client.rename_doc",doctype="Customer",old_name=source,new_name=target,merge=1)
        self._masters.get("Customer",set()).discard(source)

    async def current(self, doctype: str, identity: str) -> dict[str, Any] | None:
        """这个身份当前有效（已提交）的那张单；没有返回 None。"""

        index = await self._read_index(doctype, fields=["name", "bizhub_source_key", "docstatus"],
                                          filters=[["docstatus", "=", 1]], key=_source_identity, name="sales_identity")
        if index is not None:
            # 只读范围：这类单的有效单走共用的账本只读副本，按身份分好组（与下面逐个模糊查询认的是同一批单）
            rows = list({row["name"]: row for row in index.get(identity, ()) if row.get("bizhub_source_key")}.values())
            if len(rows) > 1:
                raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
            return dict(rows[0]) if rows else None
        # 新写法、旧写法、整库搬迁写的来源键一次任一命中（模糊查询会多查到，下面按身份核对、按单号去重）。
        patterns = {*source_key_patterns(identity), *source_key_patterns(source_identity(identity))}
        rows = await self.erp.list(doctype, fields=["name", "bizhub_source_key", "docstatus"], filters=[["docstatus", "=", 1]],
                                   or_filters=[["bizhub_source_key", "like", pattern] for pattern in sorted(patterns)])
        rows = list({row["name"]: row for row in rows if identity_of(row["bizhub_source_key"]) == identity}.values())
        if len(rows) > 1:
            raise LedgerError(f"{identity} 在账本里有 {len(rows)} 张有效单，先查清")
        return rows[0] if rows else None

    async def current_line(self, identity: str) -> tuple[str, dict[str, Any]] | None:
        for doctype in ("Sales Invoice",):
            row = await self.current(doctype, identity)
            if row is not None:
                return doctype, row
        return None

    async def _fresh_key(self, doctype: str, key: str) -> str:
        taken = {row["bizhub_source_key"] for row in await self.erp.list(
            doctype, fields=["bizhub_source_key"], filters=[["bizhub_source_key", "like", f"{key}%"]])}
        if key not in taken:
            return key
        n = 1
        while f"{key}~{n}" in taken:
            n += 1
        return f"{key}~{n}"

    async def _payments_on(self, invoice_name: str) -> list[dict[str, Any]]:
        index = await self._read_index("Payment Entry", fields=[
            "name", "`tabPayment Entry Reference`.reference_name as reference_name"], filters=[["docstatus", "=", 1]],
            key=lambda row: row.get("reference_name"), name="payments_on")
        if index is not None:
            return list({row["name"]: {"name": row["name"]} for row in index.get(invoice_name, ())}.values())
        return await self.erp.list("Payment Entry", fields=["name"], filters=[
            ["Payment Entry Reference", "reference_name", "=", invoice_name], ["docstatus", "=", 1]])

    async def _run(self, actions: list[dict[str, Any]]) -> dict[str, str]:
        """把这一串动作一次交给它（在“只预览”里就只算不存），返回 新单的引用名 → 单号。
        在 ``together()`` 里只攒着，返回的单号是 ``$引用名``，出来后用 ``resolve`` 换成真单号。"""

        from backend.kernel.runtime.public import is_preview_only

        if not actions:
            return {}
        if self._pending is not None:
            self._pending.extend(actions)
            return {action["ref"]: f"${action['ref']}" for action in actions if action.get("ref")}
        await self._validate_payments(actions)
        marker = await self.erp.get("Payer Entity", self.config.marker)
        if marker.get("name") != self.config.marker:
            raise LedgerError("销售站点标记不可读，停止")
        result = await self.erp.apply(actions, preview=is_preview_only())
        return dict(result.get("created") or {})

    async def _validate_payments(self, actions):
        """核整个最终动作串（新开的收款、付款对账），按动作先后走一遍挂接状态：撤销挂接、作废收款当场把那时挂着的数
        还给应收单和收款，再挂按那时剩下的核。核不过零请求。
        为什么按先后：执行器就按这个顺序一步步办；同一批里先挂、再撤、再挂同一对（#2436），撤掉的是同批前面新挂的数，
        只看开始前账上的挂接去释放、把各次挂款累加，会把已撤的也算进去误拒合法的最后一挂。超收款、超应收照旧拦。"""
        if not any(a["doctype"]=="Payment Entry" and a["op"] in ("submit","reconcile") for a in actions):
            return
        dropped={a["name"] for a in actions if a["op"]=="cancel" and a["doctype"]=="Sales Invoice"}
        planned={"$"+a["ref"]:a["doc"] for a in actions
            if a["op"]=="submit" and a["doctype"]=="Sales Invoice" and a.get("ref")}
        payments={}   # 收款单 → [身份, 收款金额, 客户, {应收单: 此刻挂着的数}]
        room={}       # 应收单 → [身份, 客户, 公司, 此刻还能挂多少]
        async def payment(name):
            if name not in payments:
                old=await self.erp.get("Payment Entry",name)
                links={}
                if old.get("docstatus")==1:
                    # 挂在这次作废的应收单上的不算占用（和应收单一起撤掉）
                    for ref in old.get("references") or []:
                        if ref["reference_name"] not in dropped:
                            links[ref["reference_name"]]=links.get(ref["reference_name"],_ZERO)+Decimal(str(ref.get("allocated_amount") or 0))
                payments[name]=[identity_of(old["bizhub_source_key"]),Decimal(str(old["paid_amount"])),old["party"],links]
            return payments[name]
        async def invoice(key):
            if key not in room:
                doc=planned.get(key) or await self.erp.get("Sales Invoice",key)
                remaining=(sum((Decimal(str(r["qty"]))*Decimal(str(r["rate"])) for r in doc["items"]),_ZERO)
                    +sum((Decimal(str(r.get("tax_amount") or 0)) for r in doc.get("taxes") or []),_ZERO)
                    if key in planned else Decimal(str(doc["outstanding_amount"])))
                room[key]=[identity_of(doc["bizhub_source_key"]),doc.get("customer"),doc.get("company"),remaining]
            return room[key]
        async def release(links,keys):
            for key in keys:
                amount=links.pop(key,_ZERO)
                if amount:
                    (await invoice(key))[3]+=amount
        async def attach(state,references):
            identity,amount,party,links=state
            for ref in references:
                key=ref["reference_name"];requested=Decimal(str(ref["allocated_amount"]))
                target=await invoice(key)
                if target[1]!=party or target[2]!=self.config.company:
                    raise LedgerError("收款客户或公司与应收单不符")
                remaining=target[3].quantize(Decimal("0.01"))
                if requested<0 or requested>remaining:
                    raise SalesAllocationConflict(identity,amount,target[0],remaining,requested)
                target[3]-=requested;links[key]=links.get(key,_ZERO)+requested
            total=sum(links.values(),_ZERO)   # 挂完以后这笔收款一共挂了多少，和收款金额比
            if total>amount:
                raise SalesAllocationConflict(identity,amount,"本笔收款可分配余额",amount,total)
        for action in actions:
            if action["doctype"]!="Payment Entry":
                continue
            if action["op"]=="submit":
                doc=action["doc"]
                state=[identity_of(doc["bizhub_source_key"]),Decimal(str(doc["paid_amount"])),doc["party"],{}]
                if action.get("ref"):
                    payments["$"+action["ref"]]=state
                await attach(state,doc.get("references") or [])
            elif action["op"]=="cancel":
                links=(await payment(action["name"]))[3]
                await release(links,list(links))
            elif action["op"]=="unreconcile":
                await release((await payment(action["name"]))[3],[ref["reference_name"] for ref in action["references"]])
            elif action["op"]=="reconcile":
                await attach(await payment(action["name"]),action.get("allocations") or [])

    def _new_ref(self, base: str) -> str:
        if self._pending is None:
            return base
        self._refs += 1
        return f"{base}{self._refs}"

    @asynccontextmanager
    async def together(self):
        """一件事（一张单的几行、撤旧挂再挂新值）里的所有写，拼成一次请求：要么全成、要么全不成。
        里面读到的都是这件事开始前它那边的样子；同一张收款被几行改挂时，按前面已排的挂接接着算。"""

        if self._pending is not None:
            yield self
            return
        self._pending, self._ref_identity, self._created = [], {}, {}
        self._planned_links = {}
        try:
            yield self
            actions, self._pending = self._pending, None
            self._created = await self._run(actions)
        finally:
            self._pending = None
            self._planned_links = {}

    def resolve(self, name: str) -> str:
        """``together()`` 里拿到的 ``$引用名`` → 真单号。"""

        return self._created.get(name[1:], name) if name.startswith("$") else name

    # ---------------------------------------------------------- 主数据：缺的随同一次请求补上（预览时也不真建）

    async def item_group(self, *, kind: str | None = None, name: str | None = None) -> tuple[str, list[dict[str, Any]]]:
        """新建货品挂的原生分组：按企业分组参数认（``item_group_for``，全系统建货品认分组只此一处），连同缺了要先建的那一支；
        企业没给参数照旧挂第一个叶子组（和采购同一做法）。"""
        from backend.modules.platform.operations.public import item_group_for, item_group_tree_actions

        from .policy import settlement_policy

        rules = settlement_policy().item_groups()
        group = item_group_for(rules, kind=kind, name=name)
        if not group:
            return await self._first_leaf_group("Item Group"), []
        needed = {group} | {node["name"] for node in rules.get("tree") or () if group in (node.get("children") or ())}
        return group, [action for action in item_group_tree_actions(rules) if action["name"] in needed]

    async def customer_actions(self, customer: str) -> list[dict[str, Any]]:
        """缺客户就建：销售单、发货单、收款凡引用客户的写入都用这一处，排在同一请求里引用它的单据前面。

        客户按往来方现在的正式名认（发货单、销售单引用的就是它）。全量历史站上客户由主档入口先建好，
        这里只会认到已有；不带编号新建会被扩展包拒。"""
        if not customer or await self._have("Customer", customer):
            return []
        group, territory = await self._new_customer_placement()
        return [{"op": "ensure", "doctype": "Customer", "name": customer, "doc": {
            "customer_name": customer, "customer_type": "Company", "customer_group": group, "territory": territory}}]

    async def _ensure_actions(self, *, customer: str = "", item: tuple[str, str] | None = None,
                              entity: str = "", unit: str = "Nos") -> list[dict[str, Any]]:
        actions: list[dict[str, Any]] = await self.customer_actions(customer)
        if item and not await self._have("Item", item[0]):
            group, tree = await self.item_group(name=item[1])
            actions += tree
            actions.append({"op": "ensure", "doctype": "Item", "name": item[0], "doc": {
                "item_code": item[0], "item_name": item[1][:140], "item_group": group,
                "stock_uom": unit, "is_stock_item": 1, "include_item_in_manufacturing": 0,
                "item_defaults": [{"company": self.config.company, "income_account": (await self.accounts())["income"]}]}})
        if entity_dimension(entity) and not await self._have("Payer Entity", entity):
            actions.append({"op": "ensure", "doctype": "Payer Entity", "name": entity, "doc": {"entity_name": entity}})
        return actions

    # ---------------------------------------------------------- 销售行

    async def net_sales_invoice(self, name: str, *, doctype: str = "Sales Invoice") -> dict[str, Any]:
        """一张销售应收，金额按退货后的净额给：原单＋指回它的毛坯退货发票（起算日后退货不再改写原单），
        和原来“改写原单”时读到的同一个数。别的单据原样读。"""

        doc = await self.erp.get(doctype, name)
        if doctype != "Sales Invoice":
            return doc
        credits = await self.erp.list("Sales Invoice", fields=["name", "grand_total"], filters=[
            ["docstatus", "=", 1], ["is_return", "=", 1], ["return_against", "=", name],
            ["bizhub_source_key", "like", "bos:sales_return:%"]])
        if not credits:
            return doc
        return {**doc, "grand_total": float(Decimal(str(doc["grand_total"])) + sum(
            (Decimal(str(row["grand_total"])) for row in credits), _ZERO))}

    async def put_opening(self, identity: str, *, customer: str, amount: Decimal, posting_date: date,
                          remarks: str = "") -> LedgerRef:
        """开一张期初应收单（账本按期初开账，见 ``opening_receivables``）：照切换时已开的期初单的样子（期初标记、货品、
        过渡科目），只换客户、金额、日期。已有同身份的期初单就零写入（金额对不上由调用方先拦）。"""

        found = await self.current("Sales Invoice", identity)
        if found is not None:
            return LedgerRef("Sales Invoice", found["name"], found["bizhub_source_key"], identity)
        template = await self.erp.list("Sales Invoice", fields=["name"], filters=[
            ["is_opening", "=", "Yes"], ["docstatus", "=", 1], ["bizhub_source_key", "like", "bizhub:sales:opening:%"]])
        if not template:
            raise LedgerError("账本里没有可照的期初应收单（切换时开的那两张），先查清")
        old = await self.erp.get("Sales Invoice", template[0]["name"])
        row = (old.get("items") or [{}])[0]
        content = {"customer": customer, "amount": str(amount), "posting": posting_date.isoformat(), "opening": True}
        doc = {"customer": customer, "company": self.config.company, "posting_date": posting_date.isoformat(),
               "set_posting_time": 1, "is_opening": "Yes", "update_stock": 0, "ignore_pricing_rule": 1, "taxes": [],
               "taxes_and_charges": "", "disable_rounded_total": 1,
               "bizhub_source_key": await self._fresh_key("Sales Invoice", f"{identity}:{digest(content)}"),
               "items": [{"item_code": row["item_code"], "description": row.get("description") or row["item_code"],
                          "qty": 1.0, "rate": float(amount), "price_list_rate": float(amount),
                          "income_account": row["income_account"]}]}
        if remarks:
            doc.update(remarks=remarks)
        actions = await self._ensure_actions(customer=customer)
        ref = self._new_ref("opening")
        self._ref_identity[f"${ref}"] = identity
        actions.append({"ref": ref, "op": "submit", "doctype": "Sales Invoice", "doc": doc})
        created = await self._run(actions)
        return LedgerRef("Sales Invoice", created.get(ref, f"${ref}"), doc["bizhub_source_key"], identity)

    # ---------------------------------------------------------- 挂接：原生付款对账、撤销挂接，收款单不作废重开

    async def _links(self, payment_name: str) -> dict[str, Decimal]:
        """这张收款单现在挂在哪几张应收单上、各多少（应收单号 → 金额）；一起办里按前面已排的动作算。"""

        if self._pending is not None and payment_name in self._planned_links:
            return dict(self._planned_links[payment_name])
        links: dict[str, Decimal] = {}
        for ref in (await self.erp.get("Payment Entry", payment_name)).get("references") or []:
            if ref.get("reference_doctype") == "Sales Invoice":
                links[ref["reference_name"]] = links.get(ref["reference_name"], _ZERO) + Decimal(str(ref.get("allocated_amount") or 0))
        return links

    def _relink_actions(self, payment_name: str, old: Mapping[str, Decimal], new: Mapping[str, Decimal]) -> list[dict[str, Any]]:
        """从 ``old`` 改成 ``new``：数变了的先撤（撤销挂接），再按新数挂（付款对账）；一样的不动。"""

        drop = sorted(name for name, amount in old.items() if amount and new.get(name, _ZERO) != amount)
        add = sorted((name, amount) for name, amount in new.items() if amount and old.get(name, _ZERO) != amount)
        actions: list[dict[str, Any]] = []
        if drop:
            actions.append({"op": "unreconcile", "doctype": "Payment Entry", "name": payment_name, "references": [
                {"reference_doctype": "Sales Invoice", "reference_name": name} for name in drop]})
        if add:
            actions.append({"op": "reconcile", "doctype": "Payment Entry", "name": payment_name, "allocations": [
                {"reference_doctype": "Sales Invoice", "reference_name": name, "allocated_amount": float(amount)}
                for name, amount in add]})
        if self._pending is not None:
            self._planned_links[payment_name] = {name: amount for name, amount in new.items() if amount}
        return actions

    # ---------------------------------------------------------- 收款

    async def put_payment(self, identity: str, payment: Payment) -> LedgerRef:
        """建或改一笔收款（含它挂在哪几条销售行上）；内容没变就零写入。只是挂接变了的，用它自带的撤销挂接、付款对账改，
        收款单不作废重开；收款本身（客户、日期、金额、方式、流水号、主体）变了才作废旧单、建新单，一次办完。
        挂的数超过那条行还欠的，它会整笔拒收（原收款原样还在）。"""

        key = f"{identity}:{digest(payment.content())}"
        found = await self.current("Payment Entry", identity)
        # 账本上的付款方式得是咱们会写的那几种：切换照抄写进去的“unknown”要按本地口径重开（摘要也可能一样）。
        # 来源键里的摘要原生改挂以后就旧了，只按单子现在的实际内容比。
        if found is not None and await self._payment_mode_known(found["name"]):
            current = await self.current_payment(identity)
            if replace(current, allocations={}).content() == replace(payment, allocations={}).content():
                await self._run(self._relink_actions(found["name"], await self._links(found["name"]),
                                                     await self._allocation_names(payment.allocations)))
                return LedgerRef("Payment Entry", found["name"], found["bizhub_source_key"], identity)
        references = [{"reference_doctype": "Sales Invoice", "reference_name": name, "allocated_amount": float(allocated)}
                      for name, allocated in sorted((await self._allocation_names(payment.allocations)).items())]
        actions = await self._ensure_actions(customer=payment.customer, entity=payment.entity)
        if found is not None:
            actions.append({"op": "cancel", "doctype": "Payment Entry", "name": found["name"]})
            self._planned_links.pop(found["name"], None)
        accounts = await self.accounts()
        posting = payment.posting_date.isoformat()
        doc = {"payment_type": "Receive", "company": self.config.company, "party_type": "Customer", "party": payment.customer,
               "posting_date": posting, "set_posting_time": 1, "paid_from": accounts["receivable"], "paid_to": accounts["bank"],
               "paid_amount": float(payment.amount), "received_amount": float(payment.amount),
               "reference_no": payment.reference_no or identity, "reference_date": posting,
               "mode_of_payment": await require_enabled_payment_mode(self.erp, payment.payment_method) or None,
               "payer_entity": entity_dimension(payment.entity), "bizhub_route": payment.route, "bizhub_basis": payment.basis,
               "bizhub_source_key": await self._fresh_key("Payment Entry", key), "references": references}
        if payment.remarks:
            # 不标“自定义备注”它会在提交时用自己生成的说明盖掉。
            doc.update(custom_remarks=1, remarks=payment.remarks)
        if found is not None:
            doc["amended_from"] = found["name"]
        ref = self._new_ref("payment")
        actions.append({"ref": ref, "op": "submit", "doctype": "Payment Entry", "doc": doc})
        created = await self._run(actions)
        return LedgerRef("Payment Entry", created.get(ref, f"${ref}"), doc["bizhub_source_key"], identity)

    async def _allocation_names(self, allocations: Mapping[str, Decimal]) -> dict[str, Decimal]:
        """销售行身份 → 应收单号（一起办里刚排了新建的认它的引用名）。"""

        names: dict[str, Decimal] = {}
        for line_identity_, allocated in sorted(allocations.items()):
            if not allocated:
                continue
            pending = next((name for name, value in self._ref_identity.items() if value == line_identity_), None) if self._pending is not None else None
            target = {"name": pending} if pending else await self.current("Sales Invoice", line_identity_)
            if target is None:
                raise LedgerError(f"收款要挂的销售行 {line_identity_} 在账本里没有有效的应收单")
            names[target["name"]] = names.get(target["name"], _ZERO) + Decimal(str(allocated))
        return names

    async def _payment_mode_known(self, name: str) -> bool:
        """账本上这笔收款的付款方式是不是咱们会写的那几种（转账／现金／承兑／其他，或留空）。
        不是的（如切换照抄时写进去的“unknown”）读回时当成和本地不一样，重开时按本地口径写（认不出就留空）。"""

        mode = (await self.erp.get("Payment Entry", name)).get("mode_of_payment")
        return mode in (None, "", *PAYMENT_MODE_NAMES.values())

    @staticmethod
    def payment_method(value: str | None) -> str:
        return payment_mode_code(value)

    async def current_payment(self, identity: str) -> Payment | None:
        """按它那边这笔收款现在的样子还原成 ``Payment``（改挂接时只换挂接、别的照旧）。"""

        found = await self.current("Payment Entry", identity)
        if found is None:
            return None
        doc = await self.erp.get("Payment Entry", found["name"])
        return Payment(customer=doc["party"], amount=Decimal(str(doc["paid_amount"])),
                       posting_date=date.fromisoformat(str(doc["posting_date"])),
                       entity=entity_of(doc),
                       reference_no="" if doc.get("reference_no")==identity else doc.get("reference_no") or "",
                       allocations=await self.payment_allocations(identity), route=doc.get("bizhub_route") or "",
                       basis=doc.get("bizhub_basis") or "", payment_method=self.payment_method(doc.get("mode_of_payment")),
                       remarks=str(doc.get("remarks") or "") if doc.get("custom_remarks") else "",
                       mode_name=str(doc.get("mode_of_payment") or ""))

    async def payment_allocations(self, identity: str) -> dict[str, Decimal]:
        """这笔收款现在挂在哪几条销售行上（按销售行身份）。"""

        found = await self.current("Payment Entry", identity)
        if found is None:
            return {}
        doc = await self.erp.get("Payment Entry", found["name"])
        result: dict[str, Decimal] = {}
        for ref in doc.get("references") or []:
            if ref.get("reference_doctype") != "Sales Invoice":
                continue
            invoice = await self.erp.get("Sales Invoice", ref["reference_name"])
            target = identity_of(invoice.get("bizhub_source_key") or "")
            result[target] = result.get(target, _ZERO) + Decimal(str(ref.get("allocated_amount") or 0))
        return result

    async def customer_unbilled(self, customer: str, as_of: date) -> dict[str, Decimal]:
        """扩展包“按总数对账”报表：这家客户截到这天每个货品还剩多少没开票 {货品名: 数量}。"""

        message = await self.erp.call("frappe.desk.query_report.run", report_name="Customer Totals Reconciliation",
                                      filters={"customer": customer, "as_of_date": as_of.isoformat()},
                                      ignore_prepared_report=True)
        if not isinstance(message, dict) or not isinstance(message.get("result"), list):
            raise LedgerUnavailable("账本返回不完整：按总数对账")
        return {str(row["item_name"]): Decimal(str(row.get("remaining_qty") or 0))
                for row in message["result"] if isinstance(row, dict) and row.get("item_code")}

    async def customer_receivable(self, as_of: date) -> dict[str, Decimal]:
        """它自带“应收汇总”报表：每家应收单减收款，预收算负。"""

        message = await self.erp.call("frappe.desk.query_report.run", report_name="Accounts Receivable Summary", filters={
            "company": self.config.company, "report_date": as_of.isoformat(), "ageing_based_on": "Posting Date",
            "range": "30, 60, 90, 120"}, ignore_prepared_report=True)
        if not isinstance(message, dict) or not isinstance(message.get("result"), list):
            raise LedgerUnavailable("账本返回不完整：应收汇总")
        totals: dict[str, Decimal] = {}
        for row in message["result"]:
            if isinstance(row, dict) and row.get("party"):
                if "total_due" not in row:
                    raise LedgerUnavailable("账本返回不完整：应收汇总缺少含预收的欠款")
                totals[str(row["party"])] = totals.get(str(row["party"]), _ZERO) + Decimal(str(row["total_due"]))
        return totals


__all__ = [
    "ErpClient", "Ledger", "LedgerConfig", "LedgerError", "LedgerRef", "LedgerUnavailable", "Payment",
    "UNSPECIFIED_ENTITY", "base_key", "digest", "identity_of", "item_code", "ledger_config",
    "line_identity", "payment_identity",
]
