"""销售负责方的账本物化；本地版本只保留决策和来源，钱不再写旧结算表。"""
from __future__ import annotations

import json
from contextvars import ContextVar
from contextlib import asynccontextmanager
from datetime import date, timedelta
from decimal import Decimal
from typing import Any, Mapping
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession
from backend.kernel.runtime.public import ROW_REFS_KEY, legacy_row_ref
from .delivery_note_correction import requirement_labels
from .erpnext_ledger import Ledger, LedgerError, Payment, entity_dimension, entity_of, identity_of, line_identity, payment_identity

_CANCELLED_PAYMENTS = ContextVar("sales_cancelled_payment_decisions", default=frozenset())
_APPLIED_PAYMENTS = ContextVar("sales_applied_payment_decisions", default={})
_CUSTOMER_MERGE = ContextVar("sales_customer_merge", default=None)
_RECEIVABLE_CHANGE = ContextVar("sales_receivable_change", default=None)


@asynccontextmanager
async def receivable_change(db):
    """整份合同的逐件改价先核对完，再按每张出货的最终定价更正。"""
    if _RECEIVABLE_CHANGE.get() is not None:
        yield
        return
    pending={}
    token=_RECEIVABLE_CHANGE.set(pending)
    try:
        yield
    finally:
        _RECEIVABLE_CHANGE.reset(token)
    if not pending:
        return
    for document_id,(rows,match_orders,patches) in pending.items():
        await refresh_sales_money(db,document_id,rows,match_orders,patches=patches or None)


@asynccontextmanager
async def customer_merge_references(db, source_id, target_id):
    """整户合并只改本地关联并留审计；原生客户及凭据在现有finish最后统一并。"""
    ledger=Ledger.open()
    try:
        await ledger.customer_merge_actions(await party_name(db,source_id), await party_name(db,target_id))
    finally:
        await ledger.close()
    token=_CUSTOMER_MERGE.set((int(source_id),int(target_id)))
    try:
        yield
    finally:
        _CUSTOMER_MERGE.reset(token)


async def erpnext_money_links(db, order_ids, *, require_reference=False):
    """这几行出货在 ERPNext 上挂着的钱：它们的销售单上挂的收款、分到的增值税发票（读 ERPNext，不读 11-13 起已停写的老挂接表）。
    返回 {"erpnext_payment_entries": [...], "erpnext_vat_invoices": [...]}，没有的那项不给；读不到账本照常报错，不当成“没挂钱”放过。"""
    from backend.modules.platform.operations.public import DOCTYPE as VAT_INVOICE

    ledger = Ledger.open()
    try:
        names = set()
        for reference in order_ids:
            invoices, _ = await shipment_invoices(db, ledger, reference, require_reference=require_reference)
            names.update(invoices)
        if not names:
            return {}
        names=sorted(names)
        payments=await ledger.erp.list("Payment Entry",fields=["name"],filters=[
            ["Payment Entry Reference","reference_name","in",names],["docstatus","=",1]])
        vat_invoices=await ledger.erp.list(VAT_INVOICE,fields=["name"],filters=[
            ["VAT Invoice Allocation","reference_name","in",names],["docstatus","=",1]])
        found={"erpnext_payment_entries":sorted({row["name"] for row in payments}),
               "erpnext_vat_invoices":sorted({row["name"] for row in vat_invoices})}
        return {key:value for key,value in found.items() if value}
    finally:
        await ledger.close()


async def customer_payment_count(db,party_id):
    ledger=Ledger.open()
    try:
        rows=await ledger.erp.list("Payment Entry",fields=["name"],filters=[
            ["company","=",ledger.config.company],["party_type","=","Customer"],
            ["party","=",await party_name(db,party_id)],["docstatus","=",1]])
        return len(rows)
    finally:
        await ledger.close()


def ledger_entries(rows):
    return [list(entry) for entry in (rows or {}).get("ledger") or ()]


def legacy_ids(rows, table):
    return [int(row_id) for name, row_id in (rows or {}).get(ROW_REFS_KEY) or () if name == table]


async def current_party_id(db: AsyncSession, party_id: Any) -> int | None:
    """主体合并过的往来方顺着“接替方”找到现在那一家（账本里旧客户已并过去，不能再按旧名建回来）。"""


    if party_id in (None, ""):
        return None
    return await _page_cached(("current_party_id",int(party_id)), lambda: _current_party_id(db,int(party_id)))


async def _current_party_id(db: AsyncSession, party_id: int) -> int:
    from backend.modules.master_data.public import entity_record

    current, seen = int(party_id), set()
    while current not in seen:
        seen.add(current)
        party = await entity_record(db, "party", current)
        if party is None or not party.successor_party_id:
            return current
        current = int(party.successor_party_id)
    return current


async def party_name(db: AsyncSession, party_id: Any, fallback: Any = "") -> str:
    from backend.modules.master_data.public import entity_record

    if party_id not in (None, ""):
        party = await entity_record(db, "party", await current_party_id(db, party_id))
        if party is not None:
            return str(party.canonical_name)
    name = " ".join(str(fallback or "").split())
    if not name:
        raise ValueError("sales_ledger_customer_missing")
    return name


async def document_source(db: AsyncSession, document_id: int) -> tuple[str, str]:
    """旧 SQLite 单据头表已封存停用。"""
    _ = db
    raise ValueError(f"document_not_found:{document_id}")


async def payment_identity_for(db, document_id, prior_rows):
    entries = ledger_entries(prior_rows)
    if entries:
        return entries[0][3]
    old = legacy_ids(prior_rows, "sales_payments")
    if old:
        return legacy_row_ref("sales_payments", old[0])
    return payment_identity(*(await document_source(db, document_id)))


def allocation_line_ref(head, line):
    """历史回填行没有新行键，沿用内核旧行引用；新行只用来源行引用。"""
    from backend.kernel.runtime.public import source_line_ref
    if line.get("table") and line.get("id") is not None:
        return legacy_row_ref(line["table"],int(line["id"]))
    return source_line_ref(head.doc_type,head.source_kind,head.source_ref,str(line["line_key"]))


async def document_id_for_ref(db, doc_type, ref, *, active=True):
    """旧 SQLite 单据头表已封存停用。"""
    _ = (db, doc_type, ref, active)
    raise ValueError("sales_document_missing")


async def payment_match_lines(db, document_id, body, *, incoming=None, rule=None):
    """旧 SQLite 收款单据快照已封存停用。"""
    _ = (db, document_id, body, incoming, rule)
    return []


async def payment_document_view(db, document_id):
    """旧 SQLite 收款单据表已封存停用，返回 None。"""
    _ = (db, document_id)
    return None


async def invoice_document_view(db, document_id, *, read_ledger=True):
    """旧 SQLite 开票单据表已封存停用，返回 None。"""
    _ = (db, document_id, read_ledger)
    return None


async def snapshot_documents(db, doc_type):
    """旧 SQLite 单据快照表已封存停用，返回空列表。"""
    _ = (db, doc_type)
    return []


async def sales_ref_for_order(db, row_id, *, snapshot=None):
    """旧 SQLite 出货单据表已封存停用，直接返回历史行引用。"""
    _ = (db, snapshot)
    return legacy_row_ref("sales_orders", int(row_id))


async def sales_row_id_for_ref(db,ref):
    """只认出货身份；新账本应收不冒充本地旧行号。"""
    from backend.kernel.runtime.public import parse_line_ref,document_body
    parsed=parse_line_ref(str(ref))
    if parsed.legacy:
        return parsed.number if parsed.name=="sales_orders" else None
    if parsed.name!="sales_batch":
        return None
    docid=await document_id_for_ref(db,"sales_batch",ref)
    body=await document_body(db,docid)
    matches=[int(row["sales_order_id"]) for row in body.get("rows",{}).get("sales_money") or []
        if row["identity"]==ref or parsed.line_key is None or str(row["line_key"])==str(parsed.line_key)]
    if len(matches)>1:
        raise ValueError("sales_line_reference_ambiguous")
    return matches[0] if matches else None


async def read_sales_shipment_candidates(db, *, filters, limit, extension=None):
    """办事前现场核对，沿用销售原生发货候选。"""
    from backend.modules.sales.public import read_order_relation_candidates

    return await read_order_relation_candidates(db, filters=filters, limit=limit, extension=extension)


async def read_ledger_line_candidates(db, *, filters, limit, extension=None):
    """办事前核对：原生应收金额，附对应的正式发货行证据。"""
    from collections import defaultdict
    from datetime import timedelta
    from backend.kernel.runtime.public import parse_line_ref
    from backend.modules.master_data.public import read_party
    from backend.modules.sales.public import read_order_relation_candidates
    from .erpnext_ledger import identity_of,LedgerUnavailable
    local_filters={key:value for key,value in filters.items() if key not in {"line_ref","sales_order_id","open_only"}}
    physical=await read_order_relation_candidates(db,filters=local_filters,extension=extension,limit=1000)
    shipping = defaultdict(dict)
    for row in physical["candidates"]:
        for name in {line["name"] for line in row["invoice_lines"]}:
            shipping[name][row["detail_name"]] = row
    ledger=Ledger.open()
    try:
        flt=[["company","=",ledger.config.company],["docstatus","=",1]]
        if filters.get("customer_party_id") is not None:
            flt.append(["customer","=",await party_name(db,filters["customer_party_id"])])
        from backend.modules.platform.operations.public import allocation_index,with_tax_fields
        taxed=await allocation_index(ledger.erp,"Sales Invoice")
        rows=await _fold_return_invoices(ledger,flt,[with_tax_fields(row,taxed) for row in await ledger.erp.list("Sales Invoice",fields=["name","customer","posting_date",
            "grand_total","outstanding_amount","bizhub_source_key","is_return","return_against"],
            filters=flt,order_by="posting_date desc,name desc")])
        output=[];seen=set()
        wanted=str(filters.get("line_ref") or "")
        invoice_scope = None
        if filters.get("sales_order_id"):
            names, _ = await shipment_invoices(db, ledger, filters["sales_order_id"])
            invoice_scope = set(names)
        physical_keys={"product_id","product_spec_id","target_spec","po_number","weight_g","tracking_no","recipient",
                       "source_message_id","source_wechat_message_ids","batch_no","bizhub_source_key"}
        for row in rows:
            if not row.get("bizhub_source_key"):
                continue
            if invoice_scope is not None and row["name"] not in invoice_scope:
                continue
            ref = identity_of(row["bizhub_source_key"])   # 搬迁键也认回老行，见 erpnext_ledger.identity_of
            try:
                parsed=parse_line_ref(ref)
            except ValueError:
                continue
            if ref in seen:
                raise LedgerUnavailable("同一销售来源存在多张有效应收，须核对")
            seen.add(ref)
            if wanted and ref!=wanted:
                continue
            shipments = list(shipping[row["name"]].values())
            if physical_keys & set(filters) and not shipments:
                continue
            shipment = shipments[0] if len(shipments) == 1 else {}
            if any(key not in row for key in ("grand_total","outstanding_amount","posting_date","customer")):
                raise LedgerUnavailable("账本候选返回不完整")
            day=date.fromisoformat(str(shipment.get("business_date") or row["posting_date"])[:10])
            if filters.get("business_date"):
                end=filters["business_date"];start=end-timedelta(days=int(filters.get("activity_window_days") or 0))
                if not start<=day<=end:
                    continue
            if filters.get("open_only") and Decimal(str(row["outstanding_amount"]))<=0:
                continue
            native=await ledger.erp.get("Sales Invoice",row["name"])
            items=native.get("items") or []  # 原单的出货件数和单价；退货另在退货发票上
            quantity=sum((Decimal(str(item["qty"])) for item in items),Decimal(0))
            party = await read_party(db, canonical_name=row["customer"])
            output.append({**shipment,"line_ref":ref,
                "shipment_references":[row["reference"] for row in shipments],
                "sales_order_id":parsed.number if parsed.legacy and parsed.name=="sales_orders" else None,
                "business_date":day,"customer_party_id":party.id if party else None,"customer_name":row["customer"],
                "product_name":shipment.get("product_name") or " / ".join(str(item.get("description") or item["item_code"]) for item in items),
                "quantity":quantity,"unit_price":Decimal(str(items[0]["rate"])) if len(items)==1 else None,
                "total_amount":Decimal(str(row["grand_total"])),"net_receivable":Decimal(str(row["grand_total"])),
                "outstanding_amount":Decimal(str(row["outstanding_amount"])),
                "invoiced_amount":Decimal(str(row.get("bizhub_invoiced_amount") or 0)),"ledger_document":row["name"]})
        return {**{key:value for key,value in physical.items() if key!="candidates"},"candidates":output[:limit],"truncated":len(output)>limit}
    finally:
        await ledger.close()


async def _invoice_document_id(db, ref="", row_id=None):
    _ = (db, ref, row_id)
    raise ValueError("sales_invoice_document_missing")


async def invoice_for_ref(db,ref="",row_id=None):
    view=await invoice_document_view(db,await _invoice_document_id(db,ref,row_id))
    if view is None or view.status!="confirmed":
        raise ValueError("sales_invoice_not_confirmed")
    return view


async def invoice_identity(db, ref="", row_id=None):
    _ = (db, ref, row_id)
    raise ValueError("sales_invoice_not_confirmed")


async def sales_receivable_ref(db, ref):
    from backend.kernel.runtime.public import parse_line_ref
    _ = db
    sales = str(ref)
    parsed = parse_line_ref(sales)
    if (parsed.legacy and parsed.name == "tax_invoices") or (not parsed.legacy and parsed.name == "sales_invoice"):
        return sales
    if (parsed.legacy and parsed.name != "sales_orders") or (not parsed.legacy and parsed.name != "sales_batch"):
        raise ValueError("sales_allocation_line_ref_invalid")
    return sales


class AllocationResolver:
    """挂接决定两头（挂到哪条销售行、哪张票或哪笔收款）的认法只有这一份。

    同一个认法对象里，同一条出货、同一个销售身份、同一张票、同一笔收款只认一次（原来每条挂接行各认一遍，
    280 张挂接决定就是五千来次本地小查询，换票、作废、撤挂一次占写锁十秒）。``batch=True``（一趟认全部挂接）
    时出货身份从本次现取的整批出货单据快照里拿，快照里没有的照旧按单现查。不跨调用留存：每次调用新建一个，
    写入事务里后面的步骤不会读到前面认过的旧结果。"""

    def __init__(self,db,*,batch=False):
        self.db=db;self.batch=batch;self._orders=None;self._memo={};self._order_rows=[]

    async def _once(self,key,load):
        if key not in self._memo:
            self._memo[key]=await load()
        return self._memo[key]

    async def preload_orders(self, row_ids):
        _ = row_ids
        return None

    async def sales_ref(self,row_id):
        async def load():
            if self.batch and self._orders is None:
                self._orders=await _load_sales_order_snapshots(self.db)
            snapshot=(self._orders or {}).get(int(row_id))
            return await sales_ref_for_order(self.db,row_id,snapshot=snapshot) if snapshot is not None else await sales_ref_for_order(self.db,row_id)
        return await self._once(("order",int(row_id)),load)

    async def invoice(self,ref="",row_id=None):
        return await self._once(("invoice",str(ref or ""),row_id),lambda:invoice_for_ref(self.db,ref,row_id))

    async def targets(self,line,kind,*,invoice_views=None):
        from backend.kernel.runtime.public import parse_line_ref,document_body
        db=self.db
        sales=str(line.get("sales_line_ref") or "")
        if not sales and line.get("sales_order_id"):
            sales=await self.sales_ref(line["sales_order_id"])
        sales=await self._once(("receivable",sales),lambda:sales_receivable_ref(db,sales))
        parsed=parse_line_ref(sales)
        if kind=="invoice" and ((parsed.legacy and parsed.name!="sales_orders") or (not parsed.legacy and parsed.name!="sales_batch")):
            raise ValueError("sales_allocation_line_ref_invalid")
        other=str(line.get("payment_ref" if kind=="payment" else "invoice_ref") or "")
        if kind=="payment":
            if not other and line.get("payment_id"):
                other=legacy_row_ref("sales_payments",int(line["payment_id"]))
            parsed=parse_line_ref(other)
            if (parsed.legacy and parsed.name!="sales_payments") or (not parsed.legacy and parsed.name!="sales_payment"):
                raise ValueError("sales_allocation_payment_ref_invalid")
            if not parsed.legacy:
                async def payment(ref=other):
                    docid=await document_id_for_ref(db,"sales_payment",ref)
                    return await payment_identity_for(db,docid,(await document_body(db,docid)).get("rows"))
                other=await self._once(("payment",other),payment)
        else:
            if other not in (invoice_views or {}):
                other=await self._once(("invoice_identity",other,line.get("invoice_id")),
                                       lambda ref=other:invoice_identity(db,ref,line.get("invoice_id")))
        return sales,other


class AllocationIndex:
    """全部有效挂接决定一趟认全：``entries`` 是 (单头, 正文, 挂接行, 销售身份, 票或收款身份)，按单据、行的原顺序。
    ``resolver`` 给同一趟里还要认的别的挂接行（新挂、旧版本的行）共用，认过的不再认。"""

    def __init__(self,entries,resolver):
        self.entries=entries;self.resolver=resolver

    def documents(self):
        """按单据分组：[(单头, 正文, [(挂接行, 销售身份, 票或收款身份)…])…]。"""
        grouped={}
        for head,body,line,sales,other in self.entries:
            grouped.setdefault(head.id,(head,body,[]))[2].append((line,sales,other))
        return list(grouped.values())


async def allocation_index(db,kind,*,invoice_views=None,resolver=None,skip_document_id=None):
    """挂接决定“一次认全”的唯一入口：作废、撤挂、换票、开票合计、增值税发票跟随等都从这里取，不各自逐行认两头。
    ``skip_document_id``：这张挂接决定不认（正在更正的那张，按它的新内容另算）。

    同一个写事务里、本连接从上一趟到现在没写过任何东西时，直接沿用上一趟认好的（交出去的是副本）：一次换票里
    查“有没有挂着”、作废前扫挂接、查下游是同一份库，不再各认一遍。"""
    from copy import deepcopy

    async def build(resolver=resolver):
        resolver=resolver or AllocationResolver(db,batch=True)
        documents=[(head,body) for head,body in await snapshot_documents(db,f"sales_{kind}_allocation")
                   if skip_document_id is None or head.id!=skip_document_id]
        await resolver.preload_orders(line.get("sales_order_id") for _head,body in documents for line in allocation_lines(body)
                                      if not line.get("sales_line_ref"))
        entries=[]
        for head,body in documents:
            for line in allocation_lines(body):
                sales,other=await resolver.targets(line,kind,invoice_views=invoice_views)
                entries.append((head,body,line,sales,other))
        return entries,resolver

    if invoice_views is not None or resolver is not None or skip_document_id is not None:
        entries,resolver=await build()
        return AllocationIndex(entries,resolver)
    from backend.database import reuse_until_written
    entries,resolver=await reuse_until_written(db,("sales_allocation_index",kind),build)
    return AllocationIndex(deepcopy(entries),resolver)


def allocation_lines(body):
    return list((body.get("rows") or {}).get("lines_snapshot") or [
        {**body.get("document",{}).get("header",{}),**line} for line in body.get("document",{}).get("lines",[])])


async def invoice_allocated_total(db,identity):
    return sum((Decimal(str(line["allocated_amount"])) for _head,_body,line,_sales,other
                in (await allocation_index(db,"invoice")).entries if other==identity),Decimal(0))


# 结算列只留在单据决定／审计中；销售域表继续保留出货列。
SALES_MONEY_FIELDS = ("unit_price", "receivable", "price_status", "paid", "unpaid",
    "pricing_segments_json", "pricing_quantity_value", "pricing_quantity_unit", "pricing_block_count",
    "pricing_input_unit_price", "pricing_unit_price_basis", "pricing_invoice_mode", "pricing_base_unit_price",
    "pricing_invoice_status", "pricing_tax_rate", "pricing_acceptance_rate", "pricing_updated_at", "pricing_updated_by")

ITEM_PRICING_FIELDS = ("pricing_quantity_value", "pricing_block_count", "input_unit_price", "unit_price_basis",
    "invoice_mode", "tax_rate", "acceptance_rate", "receivable", "source_kind", "source_wechat_message_id",
    "updated_by", "updated_at")


def item_pricing_snapshot(items):
    return [{"rough_item_id": int(item.id), **{key: getattr(item.pricing, key, None) for key in ITEM_PRICING_FIELDS}}
            for item in items if item.pricing is not None]


def item_pricing_changed(before, after):
    from backend.kernel.runtime.public import record_canonical
    numeric={"pricing_quantity_value", "pricing_block_count", "input_unit_price", "tax_rate", "acceptance_rate", "receivable"}
    def comparable(rows):
        return sorted((int(row["rough_item_id"]), tuple((key, record_canonical("number", row.get(key))
            if key in numeric else row.get(key)) for key in ITEM_PRICING_FIELDS if key not in {"updated_by", "updated_at"})) for row in rows)
    return comparable(before) != comparable(after)


async def sales_money_view(db, order, *, read_ledger=True, snapshot=None, rough_items=None):
    """出货行视图（旧 SQLite 销售表已封存停用，保留对象属性投影与原生应收回读）。"""
    from types import SimpleNamespace

    _ = (snapshot, rough_items)
    if hasattr(order, "__table__"):
        values = {column.key: getattr(order, column.key) for column in order.__table__.columns}
    else:
        values = {key: value for key, value in vars(order).items() if not key.startswith("_")}
    values.setdefault("ledger_estimate_basis", None)
    if read_ledger and _RECEIVABLE_CHANGE.get() is None and (
        getattr(order, "customer_party_id", None) is not None or str(getattr(order, "customer_name", "") or "").strip()
    ):
        values["ledger_receivable"] = (await read_shipment_invoice_totals(db, order))["net_receivable"]
    return SimpleNamespace(**values)


async def _unmapped_order_delivery_rows(db, ledger, order_id, customer):
    """旧 SQLite 出货行定位已封存停用，返回空列表。"""
    _ = (db, ledger, order_id, customer)
    return []


async def _legacy_sales_targets(ledger, table, legacy_id):
    targets = await ledger.erp.lookup_legacy_reference(table=table, legacy_id=legacy_id)
    return [target for target in targets if target["docstatus"] == 1]


async def _order_delivery_rows(ledger, targets):
    """办事前现场核对：按原生单号和行名读有效发货行。"""
    from backend.modules.inventory.public.erpnext import InventoryLedger

    stock = InventoryLedger(config=ledger.config, erp=ledger.erp)
    return await stock.shipment_reference_lines(targets)

async def read_sales_order_rough_lines(order_ids):
    """按正式查单回读旧销售编号对应的原生逐件发货行。"""
    from backend.modules.inventory.public.erpnext import InventoryLedger, LINE_FIELD, batch_label
    from .policy import settlement_policy

    if not order_ids:
        return {}
    policy = settlement_policy()
    inventory = InventoryLedger()
    try:
        result = {}
        for order_id in sorted(set(order_ids)):
            targets = await inventory.erp.lookup_legacy_reference(table="sales_orders", legacy_id=order_id)
            lines = await inventory.shipment_reference_lines(targets)
            items = []
            for row in lines:
                if row["stock_uom"] not in {"克", "Gram", "g"}:
                    continue
                batch = await inventory.origin_batch_number(row)
                if not batch:
                    continue
                table, _, old_id = str(row.get(LINE_FIELD) or "").partition(":")
                has_legacy_id = table and table == policy.legacy_shipment_item_table and old_id.isdecimal()
                items.append({
                    "id": int(old_id) if has_legacy_id else row["detail_name"],
                    policy.shipment_batch_field: batch_label(batch, row["item_code"]).partition("@")[0],
                    "lift_date": None,
                    "weight_g": float(row["stock_qty"]),
                })
            if items:
                result[order_id] = items
        return result
    finally:
        await inventory.close()


async def _shipment_invoice_lines(erp, order_id, invoices):
    """Resolve a migrated sale's own children before using a shared invoice header."""
    from .policy import settlement_policy

    table = settlement_policy().legacy_shipment_item_table
    result = {name: set() for name in invoices}
    if not table:
        return result
    key = f"sales_orders:{order_id}"
    files = await erp.list("File", fields=["file_url"], filters=[
        ["is_private", "=", 1], ["file_name", "in", [f"legacy-sales_orders-{order_id}.json",
                                                     f"legacy-sales_orders-{order_id}-source-file.json"]]])
    children = set()
    for path in sorted({file["file_url"] for file in files}):
        raw = await erp.read_private_file(path)
        if raw is None:
            raise LedgerError("销售单的来源明细暂不可读")
        archive = json.loads(raw)
        if archive.get("key") != "opening:" + key:
            continue
        for row in archive.get("sources") or []:
            kind, _, identity = str(row.get("key") or "").partition(":")
            original = row.get("original") or {}
            if (kind == table and identity.isdecimal() and str(original.get("id")) == identity
                    and str(original.get("sales_order_id")) == str(order_id)):
                children.add(int(identity))
    for child in sorted(children):
        for target in await erp.lookup_legacy_reference(table=table, legacy_id=child):
            line = target.get("line") or {}
            if (target["doctype"] == "Sales Invoice" and target["docstatus"] == 1 and target["name"] in invoices
                    and line.get("doctype") == "Sales Invoice Item" and line.get("parentfield") == "items"):
                result[target["name"]].add(line["name"])
    return result


async def shipment_invoices(db, ledger, reference, *, require_reference=False):
    from .sales_money import invoiced_for_rows

    # A migrated shipment can also have a separate receivable. Prefer invoices
    # explicitly linked to the delivery, then use the translated invoice target.
    legacy_id = None if isinstance(reference, Mapping) else int(getattr(reference, "id", reference))
    targets = [reference] if legacy_id is None else await _legacy_sales_targets(ledger, "sales_orders", legacy_id)
    if legacy_id is None and reference["doctype"] == "Sales Order":
        order_name = reference["name"]
        scope = [["docstatus", "=", 1], ["is_return", "=", 0], ["company", "=", ledger.config.company]]
        deliveries = await ledger.erp.list("Delivery Note", fields=["`tabDelivery Note Item`.name as detail"],
            filters=[*scope, ["Delivery Note Item", "against_sales_order", "=", order_name]])
        invoice_fields = ["name", "`tabSales Invoice Item`.name as detail"]
        items = await ledger.erp.list("Sales Invoice", fields=invoice_fields,
            filters=[*scope, ["Sales Invoice Item", "sales_order", "=", order_name]])
        if deliveries:
            items += await ledger.erp.list("Sales Invoice", fields=invoice_fields, filters=[
                *scope, ["Sales Invoice Item", "dn_detail", "in", sorted({r["detail"] for r in deliveries})]])
        targets = [{"doctype": "Sales Invoice", "name": name, "line": line}
                   for name, line in sorted({(r["name"], r["detail"]) for r in items})]
    deliveries = await _order_delivery_rows(ledger, targets)
    linked = await invoiced_for_rows(ledger, [row["detail_name"] for row in deliveries]) if deliveries else None
    linked_names = set(linked["invoices"]) if linked else set()
    translated_names = {target["name"] for target in targets if target["doctype"] == "Sales Invoice"}
    if linked_names and not translated_names:
        return linked["invoices"], {**linked, "historical": False}

    from backend.modules.platform.operations.public import legacy_row_of

    selected = {}
    for target in targets:
        if target["doctype"] == "Sales Invoice":
            lines = selected.setdefault(target["name"], set())
            detail = target.get("line")
            if detail:
                lines.add(detail["name"] if isinstance(detail, Mapping) else detail)

    for name in linked_names:
        selected.setdefault(name, set())
    documents = {}
    shared = set()
    for name, lines in selected.items():
        invoice = await ledger.erp.get("Sales Invoice", name)
        if (int(invoice.get("docstatus") or 0) != 1 or int(invoice.get("is_return") or 0)
                or invoice.get("company") != ledger.config.company):
            continue
        documents[name] = invoice
        if name in linked_names:
            lines.update(row["name"] for row in invoice["items"] if row["name"] in linked["invoice_lines"])
        if legacy_id is not None and legacy_row_of(invoice.get("bizhub_source_key") or "") != ("sales_orders", legacy_id):
            shared.add(name)
    if shared:
        for name, lines in (await _shipment_invoice_lines(ledger.erp, legacy_id, shared)).items():
            selected[name].update(lines)
            if not selected[name]:
                if require_reference:
                    raise LedgerError("销售单关联了发票，但未找到属于本单的发票明细")
                return [], None

    amounts, invoice_lines = [], set()
    for name, invoice in documents.items():
        lines = selected[name]
        items = {row["name"]: row for row in invoice["items"]}
        if not lines or lines == items.keys():
            invoice_lines.update(items)
            amounts.append((Decimal(str(invoice["grand_total"])), Decimal(str((await ledger.net_sales_invoice(name))["grand_total"]))))
            continue
        if not lines.issubset(items):
            raise LedgerError("关联的发票明细已变更，请重新核对")
        invoice_lines.update(lines)
        gross = sum((Decimal(str(items[line]["amount"])) for line in lines), Decimal(0))
        fields = ["`tabSales Invoice Item`.name as detail", "`tabSales Invoice Item`.amount as amount"]
        filters = [["docstatus", "=", 1], ["is_return", "=", 1], ["return_against", "=", name]]
        credits = await ledger.erp.list("Sales Invoice", fields=fields, filters=[
            *filters, ["Sales Invoice Item", "sales_invoice_item", "in", sorted(lines)]])
        dn_details = {items[line]["dn_detail"] for line in lines if items[line].get("dn_detail")}
        if dn_details:
            returned = await ledger.erp.list("Delivery Note", fields=["`tabDelivery Note Item`.name as detail"],
                filters=[["docstatus", "=", 1], ["is_return", "=", 1], ["Delivery Note Item", "dn_detail", "in", sorted(dn_details)]])
            if returned:
                credits.extend(await ledger.erp.list("Sales Invoice", fields=fields, filters=[
                    *filters, ["Sales Invoice Item", "dn_detail", "in", sorted({r["detail"] for r in returned})]]))
        credit_amounts = {r["detail"]: Decimal(str(r["amount"])) for r in credits}
        amounts.append((gross, gross + sum(credit_amounts.values(), Decimal(0))))
    names = sorted(documents)
    if not names:
        if require_reference and not deliveries:
            raise LedgerError("销售行没有核到有效的 ERPNext 单据，请先核对原单")
        return [], None
    gross, net = (sum(values, Decimal(0)) for values in zip(*amounts))
    return names, {"gross": gross, "amount": net, "historical": not linked_names, "invoice_lines": invoice_lines}


async def read_shipment_invoice_totals(db, reference, *, ledger=None, include_payments=False, require_reference=False):
    """办事前现场核对：沿原生出货行或销售单核对当下应收和已收。"""
    if ledger is None:
        own = Ledger.open()
        try:
            return await read_shipment_invoice_totals(
                db, reference, ledger=own, include_payments=include_payments, require_reference=require_reference,
            )
        finally:
            await own.close()
    names, native = await shipment_invoices(db, ledger, reference, require_reference=require_reference)
    if not names:
        return {"net_receivable": None, "paid": None, "unpaid": None}
    invoices = [await ledger.erp.get("Sales Invoice", name) for name in names]
    unpaid = sum((Decimal(str(row["outstanding_amount"])) for row in invoices), Decimal(0))
    paid = sum((Decimal(str(row["grand_total"])) for row in invoices), Decimal(0)) - unpaid
    # Payment Entry is allocated to its parent invoice. A partial selection
    # has a known line amount but no independently attributable paid balance.
    whole_invoices = {doc["name"] for doc in invoices if doc.get("items")
                      and all(item["name"] in native["invoice_lines"] for item in doc["items"])}
    complete = whole_invoices == set(names)
    result = {"net_receivable": native["amount"], "gross_receivable": native["gross"],
              "paid": paid if complete else None, "unpaid": unpaid if complete else None,
              "invoice_paid": paid if complete else None,
              "historical": native["historical"],
              "estimated": any(bool(int(row.get("bizhub_estimated") or 0)) for row in invoices)}
    if include_payments:
        payment_names = {payment["name"] for name in names for payment in await ledger._payments_on(name)}
        result["payments"] = [await ledger.erp.get("Payment Entry", name) for name in sorted(payment_names)]
        result["invoices"] = names
        result["whole_invoices"] = sorted(whole_invoices)
    return result


async def _document_label(db, document_id):
    _ = db
    raise ValueError(f"document_not_found:{document_id}")


def _shipment_batch_ids(line, field):
    return {str(item[field]) for item in line.get("items") or () if item.get(field)}


def _delivery_match(rows, line, lines):
    """按批号认发货行；无批次的按库存货品键认，缺旧键时只允许唯一销售明细。"""
    from backend.modules.inventory.public.erpnext import LINE_FIELD, batch_label
    from .erpnext_orders import delivery_item_key
    from .policy import settlement_policy
    policy = settlement_policy()
    batch_ids = _shipment_batch_ids(line, policy.shipment_batch_field)
    if batch_ids:
        matched=[row for row in rows if batch_label(row.get("batch_no"),row["item_code"]).partition("@")[0] in batch_ids]
        if matched and len({batch_label(row.get("batch_no"),row["item_code"]).partition("@")[0] for row in matched})!=len(batch_ids):
            raise LedgerError(f"发货单上的{policy.shipment_batch_label}和这条销售对不全，先核对出货明细")
        return matched
    loose=[row for row in rows if not row.get("batch_no")]
    peers=[other for other in lines if other.get("customer_party_id")==line.get("customer_party_id") and not other.get("items")]
    if any(row.get("bizhub_no_vat_invoice") for row in loose):
        no_vat = bool(line.get("no_vat_invoice"))
        loose = [row for row in loose if bool(int(row.get("bizhub_no_vat_invoice") or 0)) == no_vat]
        peers = [other for other in peers if bool(other.get("no_vat_invoice")) == no_vat]
    stock_item_key = policy.stock_item_key
    key = stock_item_key(line)
    keyed = [(row, delivery_item_key(row.get(LINE_FIELD))) for row in loose]
    if len(peers)==1 and (not key or all(not item for _, item in keyed)):
        return loose
    matched=[row for row, item in keyed if key and item and key == policy.stock_spec_key(item)]
    if loose and (not matched or sum(stock_item_key(peer)==key for peer in peers)!=1):
        raise LedgerError(f"发货单行认不出是哪条销售（同一客户几条没{policy.shipment_batch_label}的销售），交人核对")
    return matched


def _shipment_hint(line, values, number=None):
    from .policy import settlement_policy

    policy = settlement_policy()
    values = {**values, **{key: line[key] for key in SALES_MONEY_FIELDS if key in line},
              policy.shipment_items_field: line.get("items") or []}
    hint = {"party_id": line.get("customer_party_id"), "spec": policy.stock_item_key(line),
            "no_vat_invoice": bool(line.get("no_vat_invoice") or values.get("pricing_invoice_mode") == "no_invoice"),
            "po_no": str(line.get("customer_po_number") or "").strip() or None,   # 原单上的客户订单号，写进发货单“客户采购单号”栏
            "crystals": _shipment_batch_ids(line, policy.shipment_batch_field),
            # 这一行在来源单据里的行号（从 1 起）：同票同客户同规格几行合不成一条出货时，单据负责方给每条出货行带同一个
            # 行号（``sale_line``），库存写口按它取这一行的价、订单挂接和发货要求（事项 #230、#336）。
            "line": number,
            **policy.shipment_price(values)}
    if requirement := requirement_labels().get(str(line.get("logistics_requirement") or "")):
        hint["logistics_requirement"] = requirement
    return hint


async def _link_shipment_hints(db, label, lines, hints, *, document_id=None, orders=()):
    from .plan_orders import plan_order_links

    _ = document_id
    ledger = Ledger.open()
    try:
        links = await plan_order_links(db, ledger, lines, label=label)
    finally:
        await ledger.close()
    for index, link in links.items():
        hint = hints[index]
        if review := link.get("review"):
            identity = f"sales_order:{orders[index].id}" if orders else f"shipment:{label}:{index}"
            hint["_order_review"] = {"identity": identity, **review}
            continue
        hint.update({key: link[key] for key in ("sales_order", "so_detail", "before_delivery", "after_delivery") if key in link})
        hint["note"] = "；".join(filter(None, (hint.get("note"), link["basis"])))
    return hints


@asynccontextmanager
async def shipment_prices(db, label, lines):
    """新发货与更正共用一份价目、订单行挂接与待核对事项。"""
    from backend.modules.inventory.public.erpnext import DELIVERY_PRICES

    hints = await _link_shipment_hints(db, label, lines, [_shipment_hint(line, line, number)
                                                           for number, line in enumerate(lines, 1)])
    token = DELIVERY_PRICES.set({**(DELIVERY_PRICES.get() or {}), label: hints})
    try:
        yield
    finally:
        DELIVERY_PRICES.reset(token)


async def materialize_sales_money(db, document_id, lines, orders):
    """把来源写明的价或读单选定的候选价交给库存写口；缺价由 ERPNext 按价目表取。"""
    from backend.modules.inventory.public.erpnext import DELIVERY_PRICES

    hints = [_shipment_hint(line, {column.key: getattr(order, column.key) for column in order.__table__.columns})
             for line, order in zip(lines, orders, strict=True)]
    label = await _document_label(db, document_id)
    lines = [{**line, "order_kind": order.order_kind, "notes": order.notes,
              "customer_po_number": order.customer_po_number, "rough_detail_weight_g": order.rough_detail_weight_g}
             for line, order in zip(lines, orders, strict=True)]
    hints = await _link_shipment_hints(db, label, lines, hints, document_id=document_id, orders=orders)
    DELIVERY_PRICES.set({**(DELIVERY_PRICES.get() or {}), label: hints})


async def apply_sales_pricing_patch(db: AsyncSession, patch: Any, *, document_id: int, rows: Mapping[str, Any], match_orders) -> None:
    """旧 SQLite 销售定价补丁路径已封存停用。"""
    from backend.kernel.runtime.public import DocumentKernelError
    _ = (db, patch, document_id, rows, match_orders)
    raise DocumentKernelError("legacy_document_store_retired", "旧 SQLite 销售表已封存停用")


async def refresh_sales_money(db, document_id, rows, match_orders, *, patches=None):
    from backend.kernel.runtime.public import DocumentKernelError
    _ = (db, document_id, rows, match_orders, patches)
    raise DocumentKernelError("legacy_document_store_retired", "旧 SQLite 销售表已封存停用")


async def guard_sales_customer_change(db, order_id, new_party_id):
    _ = (db, order_id, new_party_id)
    return None


def sales_pricing_changed(order,columns):
    """价格同内容保存不产生新审计；时间和操作者只是留痕。"""
    from backend.kernel.runtime.public import record_canonical
    comparable={key:value for key,value in columns.items() if key not in {"pricing_updated_at","pricing_updated_by"}}
    return any((record_canonical("number",getattr(order,key,None))!=record_canonical("number",value)
                if isinstance(value,(Decimal,int)) else getattr(order,key,None)!=value)
               for key,value in comparable.items())


async def _page_cached(key, load):
    # 只读范围（网页查看请求、后台快照重算）里整个范围共用一份，不用各页面自己套
    from backend.kernel.runtime.public import read_request_cache
    request=read_request_cache()
    cache=request.setdefault("sales_page_read_cache",{}) if request is not None else None
    if cache is None:
        return await load()
    if key not in cache:
        cache[key]=await load()
    return cache[key]


async def _sales_order_snapshots(db):
    return await _page_cached(("sales_order_snapshots",), lambda: _load_sales_order_snapshots(db))


async def _load_sales_order_snapshots(db):
    """旧 SQLite 单据快照表已封存停用，返回空映射。"""
    _ = db
    return {}


async def sales_money_views(db, orders):
    """批量读出货视图（旧 SQLite 销售表已封存停用）。"""
    return [await sales_money_view(db, order, read_ledger=False) for order in orders]


async def read_sales_ledger_workspace(db, *, as_of=None):
    """页面共用的只读账本事实；出货与证据身份留本地，金额不从冻结表补。"""
    return await _page_cached(("sales_ledger_workspace",as_of), lambda: _load_sales_ledger_workspace(db, as_of=as_of))


async def _submitted_customer_receipts(ledger, fields, *, filters=(), live=False):
    return await ledger.erp.list("Payment Entry", fields=fields, filters=[
        ["company", "=", ledger.config.company], ["docstatus", "=", 1],
        ["party_type", "=", "Customer"], ["payment_type", "=", "Receive"], *filters,
    ], order_by="posting_date desc,name desc", live=live)


async def read_erpnext_sales_receipts(
    *, start: date, end: date, by_registration: bool = False, posting_before: date | None = None,
):
    """只读日期范围内的正式收款单头，不按发票挂接拆行。登记时间用站点的本地时间。"""
    if by_registration:
        filters = [["creation", ">=", str(start)], ["creation", "<", str(end + timedelta(days=1))]]
    else:
        filters = [["posting_date", ">=", str(start)], ["posting_date", "<=", str(end)]]
    if posting_before is not None:
        filters.append(["posting_date", "<", str(posting_before)])
    ledger = Ledger.open()
    try:
        return await _submitted_customer_receipts(ledger, [
            "name", "party", "posting_date", "creation", "paid_amount", "paid_from_account_currency",
        ], filters=filters)
    finally:
        await ledger.close()


async def _load_sales_ledger_workspace(db, *, as_of=None, customer_party_id=None):
    from .erpnext_ledger import identity_of, LedgerUnavailable
    invoices=[];payments=[];seen=set()
    ledger=Ledger.open()
    try:
        scoped = customer_party_id is not None
        party_filter = ["bizhub_party_id", "=", customer_party_id] if scoped else ["bizhub_party_id", ">", 0]
        parties = {customer["name"]: int(customer["bizhub_party_id"])
                   for customer in await ledger.erp.list("Customer", fields=["name", "bizhub_party_id"],
                                                          filters=[party_filter], live=scoped)}
        filters=[["company","=",ledger.config.company],["docstatus","=",1]]
        if customer_party_id is not None:
            if not parties:
                return {"invoices": [], "payments": [], "customer_receivable": {}}
            filters.append(["customer", "in", list(parties)])
        invoice_fields=["name","customer","posting_date","grand_total","outstanding_amount","bizhub_source_key",
            "bizhub_estimated","due_date","is_return","return_against","is_opening"]
        payment_fields=["name","party","posting_date","paid_amount","received_amount","reference_no","mode_of_payment",
            "bizhub_source_key","party_type","payment_type","payer_entity","remarks",
            "`tabPayment Entry Reference`.name as reference_row","`tabPayment Entry Reference`.reference_name as invoice_name",
            "`tabPayment Entry Reference`.reference_doctype as invoice_doctype","`tabPayment Entry Reference`.allocated_amount as allocation_amount"]
        for kind,output,fields in (("Sales Invoice",invoices,invoice_fields),("Payment Entry",payments,payment_fields)):
            if kind=="Payment Entry":
                rows = await _submitted_customer_receipts(ledger, fields, live=scoped,
                    filters=[["party", "in", list(parties)]] if scoped else [])
                grouped={}
                for row in rows:
                    entry=grouped.setdefault(row["name"],{**row,"references":[]})
                    if row.get("invoice_name"):
                        entry["references"].append({"reference_name":row["invoice_name"],"reference_doctype":row["invoice_doctype"],
                            "allocated_amount":row["allocation_amount"]})
                rows=list(grouped.values())
            else:
                rows=await ledger.erp.list(kind,fields=fields,filters=filters,order_by="posting_date desc,name desc", live=scoped)
            for doc in rows:
                required=("customer","grand_total","outstanding_amount","posting_date") if kind=="Sales Invoice" else ("party","paid_amount","posting_date")
                if any(doc.get(key) is None for key in required):
                    raise LedgerUnavailable("账本返回不完整：销售金额")
                identity=identity_of(doc.get("bizhub_source_key") or "") or f"erpnext:{kind}:{doc['name']}"
                key=(kind,identity)
                if key in seen:
                    raise LedgerUnavailable("同一销售来源存在多张有效账本单，须核对")
                seen.add(key)
                name=doc.get("customer") if kind=="Sales Invoice" else doc.get("party")
                amount=Decimal(str(doc["grand_total"] if kind=="Sales Invoice" else doc["paid_amount"]))
                output.append({**doc,"identity":identity,"customer_party_id":parties.get(name),
                    "business_date":date.fromisoformat(str(doc["posting_date"])[:10]),"amount":amount,
                    "remaining":Decimal(str(doc["outstanding_amount"])) if kind=="Sales Invoice" else
                        amount-sum((Decimal(str(ref["allocated_amount"])) for ref in doc.get("references") or []),Decimal(0))})
        for receipt in payments:
            receipt["notes"] = str(receipt.get("remarks") or "")
        from .policy import settlement_policy
        balances=await ledger.customer_receivable(as_of or settlement_policy().business_write_now().date())
        report = await ledger.erp.call("frappe.desk.query_report.run", report_name="Customer Totals Reconciliation",
            filters={"company": ledger.config.company, "as_of_date": str(as_of or settlement_policy().business_write_now().date()),
                     **({"customer": next(iter(parties))} if len(parties) == 1 and scoped else {})},
            ignore_prepared_report=True)
        if not isinstance(report, dict) or not isinstance(report.get("result"), list):
            raise LedgerUnavailable("按总数对账未返回客户欠票金额")
        unbilled = {row["customer"]: Decimal(str(row["remaining_amount"])) for row in report["result"]
                    if isinstance(row, dict) and row.get("customer") and not row.get("indent")}
        workspace = {"invoices": invoices, "payments": payments, "customer_receivable": balances, "customer_unbilled": unbilled}
        if scoped:
            # Receipts may reference an invoice outside the selected party. Keep its posting date for period attribution.
            missing = {ref["reference_name"] for row in payments for ref in row["references"]} - {row["name"] for row in invoices}
            if missing:
                dates = await ledger.erp.list("Sales Invoice", fields=["name", "posting_date"], live=True,
                    filters=[["company", "=", ledger.config.company], ["docstatus", "=", 1], ["name", "in", sorted(missing)]])
                workspace["referenced_invoice_dates"] = {row["name"]: date.fromisoformat(str(row["posting_date"])[:10]) for row in dates}
        return workspace
    finally:
        await ledger.close()


# 起算日后的销售退货各开一张退货发票（ERPNext 原生 is_return＋return_against 指回原单），身份是我们的销售行号和实物退货移动号。
_RETURN_CREDIT_PREFIX="bos:sales_return"


def _return_credit_parts(identity):
    from urllib.parse import unquote
    if not str(identity).startswith(_RETURN_CREDIT_PREFIX+":"):
        return None
    order_id,movement_id,crystal=str(identity)[len(_RETURN_CREDIT_PREFIX)+1:].split(":",2)
    return int(order_id),int(movement_id),unquote(crystal) or None


async def _fold_return_invoices(ledger,filters,invoices):
    """销售退货发票并回它指回的原单：原单金额（amount、grand_total）给退货后的净额＝原单＋退货发票，
    和原来“改写原单”时读到的同一个数，值班台、大屏、代理、对账等各读者照旧算对；退货发票不再单列成一张应收。
    红字税票不在此列，照旧单列。过渡读法：页面改成原单、退货分开显示、余额用原生 outstanding_amount 时删掉。"""
    from .erpnext_ledger import identity_of
    originals={row["name"]:row for row in invoices if not row.get("is_return")}
    credits=[row for row in invoices if row.get("is_return") and row.get("return_against") in originals
             and _return_credit_parts(row.get("identity") or identity_of(row.get("bizhub_source_key") or "")) is not None]
    for row in credits:
        original=originals[row["return_against"]]
        credit=Decimal(str(row["grand_total"]))
        if "amount" in original:
            original["amount"]+=credit
        original["grand_total"]=float(Decimal(str(original["grand_total"]))+credit)
    folded={row["name"] for row in credits}
    return [row for row in invoices if row["name"] not in folded]


async def read_sales_customer_financials(db, *, year, today=None, workspace=None, party_id=None):
    """所有客户共用的应收、预收、期间收款；只取有效账本金额。

    只读范围里同一年、同一天只算一次（客户页一次请求里专项对账和客户列表各要一份，原来各算一遍）；结果只读、调用方不改。"""
    if workspace is None:
        today=today or date.today()
        if party_id is not None:
            async def read_party():
                selected = await _load_sales_ledger_workspace(db, as_of=today, customer_party_id=party_id)
                return await _read_sales_customer_financials(db, year=year, today=today, workspace=selected)
            return await _page_cached(("sales_customer_financials", int(year), today, party_id), read_party)
        return await _page_cached(("sales_customer_financials",int(year),today),
                                  lambda: _read_sales_customer_financials(db,year=year,today=today))
    return await _read_sales_customer_financials(db,year=year,today=today,workspace=workspace)


async def _read_sales_customer_financials(db, *, year, today=None, workspace=None):
    from datetime import timedelta
    today=today or date.today()
    start=date(int(year),1,1);end=date(int(year)+1,1,1)
    month=today.replace(day=1);month_end=(month.replace(day=28)+timedelta(days=4)).replace(day=1)
    workspace=workspace or await read_sales_ledger_workspace(db,as_of=today)
    invoices=workspace["invoices"];payments=workspace["payments"]
    invoice_dates = {**workspace.get("referenced_invoice_dates", {}), **{row["name"]: row["business_date"] for row in invoices}}
    party_ids = {row["customer_party_id"] for row in [*invoices, *payments] if row["customer_party_id"] is not None}
    result={}
    for party_id in party_ids:
        bills=[row for row in invoices if row["customer_party_id"]==party_id]
        receipts=[row for row in payments if row["customer_party_id"]==party_id]
        def period(first,last):
            selected=[row for row in bills if first<=row["business_date"]<last]
            received=[row for row in receipts if first<=row["business_date"]<last]
            due=sum((row["remaining"] for row in selected),Decimal(0))
            advance=sum((row["remaining"] for row in received),Decimal(0))
            # 已回款＝挂到这段时间发票上的收款＋这段时间收到、还没挂到发票上的钱（账本把它当预收冲减欠款）：
            # 和欠款（账本应收汇总，已扣预收）同一份账本口径，“已回款＋欠款”才对得上销售额。
            return {"sales_amount":sum((row["amount"] for row in selected if row.get("is_opening") != "Yes"),Decimal(0)),
                "payment_amount":sum((Decimal(str(ref["allocated_amount"])) for receipt in receipts for ref in receipt.get("references") or []
                    if ref.get("reference_name") in invoice_dates and first<=invoice_dates[ref["reference_name"]]<last),Decimal(0))
                    +sum((row["remaining"] for row in received),Decimal(0)),"payment_count":len(received),
                "outstanding_amount":due,"received_amount":sum((row["amount"] for row in received),Decimal(0)),
                "received_unallocated_amount":advance,
                "received_applied_to_prior_amount":sum((Decimal(str(ref["allocated_amount"])) for row in received for ref in row.get("references") or []
                    if ref.get("reference_name") in invoice_dates and invoice_dates[ref["reference_name"]]<first),Decimal(0))}
        current=period(start,end);monthly=period(month,month_end)
        prior=sum((row["remaining"] for row in bills if row["business_date"]<start),Decimal(0))
        advance=sum((row["remaining"] for row in receipts),Decimal(0))
        customer = await party_name(db, party_id)
        debt = workspace["customer_receivable"].get(customer, Decimal(0))
        unbilled = workspace["customer_unbilled"].get(customer, Decimal(0))
        result[party_id]={**current,"year":current,"month":monthly,"prior_outstanding_amount":prior,
            "prior_outstanding_years":sorted({row["business_date"].year for row in bills if row["business_date"]<start and row["remaining"]>0}),
            "total_outstanding_amount":debt,"net_receivable":debt,
            "debt_amount":debt,"confirmed_debt_amount":debt,"debt_basis":"ledger",
            "invoice_outstanding_amount":sum((row["remaining"] for row in bills),Decimal(0)),
            "invoice_outstanding_count":sum(row["remaining"]>0 for row in bills),
            "period_receivable":current["outstanding_amount"],"prior_receivable":prior,"unallocated_payment_total":advance,
            "unbilled_amount":unbilled,"ledger_status":"connected",
            "invoice_rows":bills,"payment_rows":receipts}
    return result


SALES_WINDOW_REPORT = "Sales Window"


async def read_erpnext_sales_month(*, start, end):
    """一段日期的销售额，读通用扩展包报表 Sales Window（口径总管 11-18 定，写在报表里）：本期有效销售单行
    （按开单日，红字退货是负数照样冲减，标估价的另记）＋本期发货单里还没开完票的行（行上没价按连着的订单行单价）。
    类别（毛坯、晶片这类）由报表照站点企业包 ``salesCategories`` 认，不在分组里的记“未分组”。

    为什么改读报表（页面取数合同，所有者 12-12，#4271）：大屏本月、本年应收和总管“按页面取数”读同一张报表、
    同一组条件取到同一个数；这里只用服务账号取行、按行相加，不另算口径。
    """
    from decimal import Decimal as D
    from .erpnext_ledger import LedgerUnavailable

    ledger = Ledger.open()
    try:
        result = await ledger.erp.read_method(
            "frappe.desk.query_report.run", report_name=SALES_WINDOW_REPORT,
            filters={"company": ledger.config.company, "from_date": str(start), "to_date": str(end)},
            ignore_prepared_report=True, are_default_filters=False)
    finally:
        await ledger.close()
    rows = result.get("result") if isinstance(result, dict) else None
    if not isinstance(rows, list):
        raise LedgerUnavailable("账本返回不完整：销售应收区间报表")
    def money(value):return D(str(value or 0))
    invoices, unbilled = [], []
    for row in rows:
        if not isinstance(row, dict) or row.get("voucher_type") not in {"Sales Invoice", "Delivery Note"}:
            continue
        line = {"document": row["voucher_no"], "customer": row.get("customer"),
                "customer_name": row.get("customer_name") or row.get("customer"), "date": str(row["posting_date"])[:10],
                "item_code": row.get("item_code"), "item_name": row.get("item_name"), "qty": money(row.get("qty")),
                "amount": money(row.get("amount")), "category": row.get("category") or "未分组"}
        if row["voucher_type"] == "Sales Invoice":
            invoices.append({**line, "uom": row.get("uom"), "rate": money(row.get("rate")),
                             "is_return": bool(row.get("is_return")), "estimated": bool(row.get("estimated"))})
        else:
            unbilled.append({**line, "priced_by_order": bool(row.get("priced_by_order"))})
    by_category = {}
    for row in invoices + unbilled:
        by_category[row["category"]] = by_category.get(row["category"], D(0)) + row["amount"]
    invoiced=sum((row["amount"] for row in invoices if not row["is_return"]),D(0))
    returned=sum((row["amount"] for row in invoices if row["is_return"]),D(0))
    open_deliveries=sum((row["amount"] for row in unbilled),D(0))
    estimated=sum((row["amount"] for row in invoices if row["estimated"]),D(0))
    return {"start":start,"end":end,"invoiced_total":invoiced,"return_total":returned,"unbilled_delivery_total":open_deliveries,
        "total":invoiced+returned+open_deliveries,"estimated_total":estimated,"by_category":by_category,
        "invoice_count":len({row["document"] for row in invoices if not row["is_return"]}),
        "delivery_count":len({row["document"] for row in unbilled}),"invoice_lines":invoices,"unbilled_delivery_lines":unbilled,
        "basis":"erpnext_invoices_plus_unbilled_deliveries"}


async def _confirmed_vat_shares(erp, vat_name):
    from backend.kernel.runtime.public import once_per_read

    async def read():
        files = await erp.list("File", fields=["file_url"], filters=[
            ["attached_to_doctype", "=", "VAT Invoice"], ["attached_to_name", "=", vat_name],
            ["is_private", "=", 1], ["file_name", "like", "legacy-sales_invoice_allocations-%.json"]])
        allocations = {}
        for url in sorted({file["file_url"] for file in files}):
            content = await erp.read_private_file(url)
            if content is None:
                raise LedgerError("税票的分摊原件暂不可读")
            envelope = json.loads(content)
            for source in envelope.get("sources") or ():
                row = source.get("original") or {}
                identity = f"sales_invoice_allocations:{row.get('id')}"
                if source.get("key") != identity or envelope.get("key") != "opening:" + identity:
                    continue
                if identity in allocations and allocations[identity] != row:
                    raise LedgerError("税票存在内容冲突的分摊原件")
                allocations[identity] = row
        return allocations

    return await once_per_read("sales_vat_allocation_originals", vat_name, read)


async def read_sales_order_invoice_links(db, reference):
    """销售单和增值税发票的挂接认 ERPNext 自己的分配行。"""
    from backend.modules.platform.operations.public import DOCTYPE, legacy_row_of

    ledger = Ledger.open()
    try:
        names, _ = await shipment_invoices(db, ledger, reference)
        if not names:
            return []
        linked = await ledger.erp.list(DOCTYPE, fields=["name"], filters=[
            ["VAT Invoice Allocation", "reference_name", "in", names], ["docstatus", "=", 1]])
        output = []
        order_id = None if isinstance(reference, Mapping) else int(getattr(reference, "id", reference))
        for name in sorted({row["name"] for row in linked}):
            vat = await ledger.erp.get(DOCTYPE, name)
            entity = await ledger.erp.get("Payer Entity", vat["payer_entity"]) if vat.get("payer_entity") else {}
            originals = await _confirmed_vat_shares(ledger.erp, name) if order_id is not None else {}
            origin = legacy_row_of(vat.get("bizhub_source_key") or "")
            shares = [(identity, Decimal(str(row["allocated_amount"]))) for identity, row in originals.items()
                      if str(row.get("sales_order_id")) == str(order_id) and row.get("status") == "confirmed"
                      and (not origin or origin[0] != "sales_invoices" or str(origin[1]) == str(row.get("invoice_id")))
                      and not row.get("reversed_at")]
            rows = [row for row in vat.get("allocations") or ()
                    if row.get("reference_doctype") == "Sales Invoice" and row.get("reference_name") in names]
            if not rows:
                continue
            # A native VAT allocation references the whole Sales Invoice, not an item.
            for allocation_ref, allocated in shares or [(rows[0]["name"], None)]:
                output.append({"invoice_id": name, "invoice_ref": name, "invoice_number": vat["invoice_no"],
                               "normalized_invoice_number": vat["invoice_no"], "issuer_tax_id": entity.get("tax_id"),
                               "invoice_date": date.fromisoformat(str(vat["posting_date"])[:10]),
                               "total_amount": Decimal(str(vat["grand_total"])),
                               "allocated_amount": allocated,
                               "allocation_ref": allocation_ref})
        return output
    finally:
        await ledger.close()


async def read_sales_invoice_matches(db, identities, *, only_order_ids=None, vat_doc=None):
    """按（票号、开票方税号）读取 ERPNext VAT Invoice 的开票挂接决定。"""
    _ = db
    wanted = {(str(number), str(tax_id)) for number, tax_id in identities}
    if vat_doc is None:
        return {}
    from backend.modules.platform.operations.public import legacy_row_of

    ledger = Ledger.open()
    try:
        entity = await ledger.erp.get("Payer Entity", vat_doc["payer_entity"])
        identity = (str(vat_doc["invoice_no"]), str(entity.get("tax_id") or ""))
        if identity not in wanted or vat_doc["direction"] != "销项":
            return {}
        origin = legacy_row_of(vat_doc.get("bizhub_source_key") or "")
        originals = await _confirmed_vat_shares(ledger.erp, vat_doc["name"])
        allocations = []
        for key, row in originals.items():
            if row.get("status") != "confirmed" or row.get("reversed_at"):
                continue
            if origin and origin[0] == "sales_invoices" and str(origin[1]) != str(row["invoice_id"]):
                continue
            order_id = int(row["sales_order_id"])
            if only_order_ids is None or order_id in only_order_ids:
                allocations.append({
                    "allocation_id": row["id"],
                    "allocation_ref": key,
                    "sales_order_id": order_id,
                    "customer_name": vat_doc.get("party_name"),
                    "allocated_amount": Decimal(str(row["allocated_amount"])),
                })
        return {identity: {
            "sales_invoice_ref": vat_doc["name"],
            "allocations": allocations,
            "native_allocations": vat_doc.get("allocations") or [],
        }}
    finally:
        await ledger.close()
