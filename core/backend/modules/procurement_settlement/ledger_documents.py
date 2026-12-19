"""ERPNext 采购来源、候选和进项税票的正式读法。"""

from __future__ import annotations

import json
from collections import defaultdict
from datetime import date, datetime
from decimal import Decimal
from typing import Any, Mapping

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.modules.master_data.public import entity_record

from .erpnext_ledger import (
    identity_of,
    UNSPECIFIED_ENTITY,
    Ledger,
    LedgerError,
    PurchaseLine,
    item_code,
    legacy_line_identity,
    line_identity,
    migrated_purchase_record,
    read_procurement_archive_original,
)

LEDGER_KEY = "ledger"
PURCHASE_DOCTYPES = ("Purchase Invoice", "Purchase Order")


async def active_ledger_doc(erp, doctype, name, *, follow=False):
    rows = await erp.list(doctype, fields=["name", "docstatus"], filters=[["name", "=", name]])
    while len(rows) == 1:
        row = rows[0]
        status = int(row["docstatus"])
        if status == 1:
            return await erp.get(doctype, row["name"])
        if status != 2 or not follow:
            break
        rows = await erp.list(doctype, fields=["name", "docstatus"],
                              filters=[["amended_from", "=", row["name"]], ["docstatus", "!=", 0]])
    return None


async def resolve_ledger_purchase(ledger, reference):
    """Resolve an ERPNext name, stable line identity or full source key."""
    if reference.startswith(("bos:", "bizhub:")):
        found = await ledger.current_line(reference)
        if found is None:
            found = await ledger.current_line(identity_of(reference))
        if found is not None:
            doctype, row = found
            doc = await ledger.erp.get(doctype, row["name"])
            if not int(doc.get("is_return") or 0):
                return doctype, doc
        return None, None
    return await active_purchase_doc(ledger.erp, reference)


async def active_purchase_doc(erp, name):
    for doctype in PURCHASE_DOCTYPES:
        doc = await active_ledger_doc(erp, doctype, name, follow=True)
        if doc is not None and not int(doc.get("is_return") or 0):
            return doctype, doc
    return None, None


def ledger_purchase_lines(doc):
    return [
        {**item, **line_quantity({
            **doc, "item_qty": item.get("qty"), "item_uom": item.get("uom"), "item_rate": item.get("rate"),
        })}
        for item in doc.get("items") or ()
    ]


async def ledger_purchase_names(erp, doctype, doc):
    names = [doc["name"]]
    previous = doc.get("amended_from")
    while previous and previous not in names:
        names.append(previous)
        previous = (await erp.get(doctype, previous)).get("amended_from")
    return names


async def supplement_ledger_purchase(db, targets, *, message_id, note):
    """Use the native timeline and private attachments for purchase evidence."""

    from backend.modules.platform.operations.public import SourceRefs, load_files

    files = {f"f{index}": file.payload()
             for index, file in enumerate(await load_files(db, SourceRefs(messages=[message_id])))}
    actions = []
    for doctype, name in dict.fromkeys(targets):
        actions.append({"op": "comment", "doctype": doctype, "name": name, "note": note})
        if files:
            actions.append({"op": "attach", "doctype": doctype, "name": name, "attachments": list(files)})
    ledger = Ledger.open()
    try:
        return (await ledger.erp.apply(actions, files=files))["status"] == "applied"
    finally:
        await ledger.close()


def ledger_entries(rows: Mapping[str, Any] | None) -> list[list[str]]:
    return [list(item) for item in (rows or {}).get(LEDGER_KEY) or ()]


def ledger_identities(rows: Mapping[str, Any] | None) -> dict[str, str]:
    """行集合里账本单的 行键 → 身份（``ledger`` 每项：类型、单号、来源键、身份、行键）。"""

    return {str(item[4]): str(item[3]) for item in ledger_entries(rows) if len(item) > 4}


async def party_name(db: AsyncSession, party_id: Any, fallback: Any = "") -> str:
    """主档合并后顺着接替方找账本里仍在用的供应方。"""

    if party_id not in (None, ""):
        current, seen = int(party_id), set()
        while current not in seen:
            seen.add(current)
            party = await entity_record(db, "party", current)
            if party is None:
                break
            if not party.successor_party_id:
                return str(party.canonical_name)
            current = int(party.successor_party_id)
    name = " ".join(str(fallback or "").split())
    if not name:
        raise ValueError("procurement_ledger_supplier_missing")
    return name


async def material_label(db: AsyncSession, material_item_id: Any, fallback: Any) -> tuple[str, str]:
    if material_item_id not in (None, ""):
        material = await entity_record(db, "material", int(material_item_id))
        if material is not None:
            return item_code(int(material_item_id), str(material.canonical_name))
    return item_code(None, str(fallback or ""))


async def purchase_material(db: AsyncSession, material_item_id: Any, item_name: Any) -> tuple[str, str] | None:
    """新采购认货品（重搬方案第 0 节第 4 号）：只认物料主数据——写了物料号的用它，没写的按品名走主数据统一查找
    （完全一致的正式名或已确认写法）。认不出回 None：转人审补主数据，不再按名称造 BH-N 货品。"""
    from .procurement_settlement_service import _resolve_material_exact

    if material_item_id in (None, ""):
        material, _method = await _resolve_material_exact(db, item_name)
        material_item_id = material.id if material is not None else None
    if material_item_id in (None, ""):
        return None
    code, name = await material_label(db, material_item_id, item_name)
    return None if code.startswith("BH-N-") else (code, name)


def _plain(value: Any) -> str:
    if value in (None, ""):
        return ""
    text = format(Decimal(str(value)).normalize(), "f") if isinstance(value, (int, float, Decimal)) else str(value).strip()
    return text


def _day(value: Any) -> date | None:
    if value in (None, ""):
        return None
    return value if isinstance(value, date) else date.fromisoformat(str(value)[:10])


def line_quantity(row: Mapping[str, Any]) -> dict[str, Any]:
    """按原生采购明细读取数量、单位和单价。"""
    rate = row.get("item_rate")
    return {"quantity": _plain(row.get("item_qty")) or None, "unit": row.get("item_uom") or None,
            "unit_price": _plain(rate) if rate not in (None, "") and Decimal(str(rate)) else None}


def _item_fields(doctype: str) -> list[str]:
    child = f"`tab{doctype} Item`"
    return [f"{child}.name as ledger_document_item", f"{child}.item_code as item_code",
            f"{child}.item_name as item_name", f"{child}.qty as item_qty",
            f"{child}.uom as item_uom", f"{child}.rate as item_rate", f"{child}.amount as item_amount"]


def ledger_business_day(doc: Mapping[str, Any], recorded: Any = None) -> date | None:
    """账本单的业务日期（页面、按月、账龄都读它）：咱们单据上记的那天优先，其次应付单带的“供应方单据日期”，
    最后才是记账日期。切换时补进账本的老单按切换时刻过账（记账日期是切换那天），记账日期不是业务日期。"""

    return (_day(recorded) or _day(doc.get("bill_date")) or _day(doc.get("posting_date"))
            or _day(doc.get("transaction_date")))


async def native_uom(db: AsyncSession, unit_id: Any, unit_text: Any) -> str | None:
    """ERPNext 计量单位名 = 主数据单位对照表里的规范名（千克、瓶……；KG／公斤／kg 都归千克）：
    先按行上认好的单位号，再按写的字查对照表。空串 = 没写单位（用货品的基本单位）。
    写了但对照表里查不到返回 None：调用方转人审，不在 ERPNext 里按原字另建单位（不然同一种单位会冒出好几个）。"""

    from .procurement_settlement_service import _resolve_unit_exact

    if unit_id not in (None, ""):
        unit = await entity_record(db, "unit", int(unit_id))
        if unit is not None and unit.display_name:
            return str(unit.display_name)
    text = " ".join(str(unit_text or "").split())
    if not text:
        return ""
    unit, _method = await _resolve_unit_exact(db, text)
    return str(unit.display_name) if unit is not None and unit.display_name else None


async def purchase_line(db: AsyncSession, line: Mapping[str, Any], *, entity: str = UNSPECIFIED_ENTITY,
                        route: str = "", basis: str = "") -> PurchaseLine:
    """内核归一后的一条采购行 → 账本里的样子（金额没有就记采购订单）。"""

    supplier = await party_name(db, line.get("supplier_party_id"), line.get("supplier"))
    material = await purchase_material(db, line.get("material_item_id"), line.get("item_name"))
    if material is None:
        # 负责方校验时已转人审，走不到这里；万一走到，宁可不记也不按名称造货品。
        raise ValueError(f"procurement_material_not_in_master_data:{line.get('item_name')}")
    code, name = material
    day = _day(line.get("business_date")) or _day(line.get("purchase_date"))
    if day is None:
        raise ValueError("procurement_ledger_date_missing")
    amount = line.get("total_amount")
    quantity, unit, price = _plain(line.get("quantity")), str(line.get("unit") or ""), _plain(line.get("unit_price"))
    uom = await native_uom(db, line.get("quantity_unit_id"), unit)
    if uom is None:
        # 负责方校验时已转人审，走不到这里；万一走到，宁可不记也不在账本里另建单位。
        raise ValueError(f"procurement_unit_not_in_master_data:{unit}")
    return PurchaseLine(
        supplier=supplier, item_code=code, item_name=str(line.get("item_name") or name), posting_date=day,
        amount=None if amount in (None, "") else Decimal(str(amount)).quantize(Decimal("0.01")),
        bill_date=_day(line.get("purchase_date")) or day, quantity=quantity, unit=unit, unit_price=price,
        entity=entity or UNSPECIFIED_ENTITY, route=route, basis=basis,
        uom=uom,
        received_date=_day(line.get("goods_received_date")),
        description=f"{line.get('item_name') or name} {quantity}{unit if quantity else ''}{f'×{price}' if price else ''}".strip(),
    )


async def read_migrated_purchase_version(erp, message_id, *, require_version=False):
    """Find a source's frozen current procurement version on its migrated native documents."""

    source_ref = str(message_id)
    parents = set()
    for doctype in ("Purchase Invoice", "Purchase Receipt"):
        rows = await erp.list(doctype, fields=["name", "bizhub_source_key"], filters=[
            ["bizhub_source_message", "=", source_ref], ["bizhub_source_key", "like", "opening:%procurements%"],
        ])
        parents.update((doctype, row["name"]) for row in rows
                       if identity_of(row["bizhub_source_key"]).startswith("bizhub:procurements:"))
    if not parents:
        return None
    return await _purchase_version_on_parents(erp, parents, message_ref=source_ref, require_version=require_version)


async def _purchase_version_on_parents(erp, parents, *, message_ref=None, target_id=None, require_version=True):
    files = await erp.list("File", fields=["attached_to_doctype", "attached_to_name", "file_url", "bizhub_source_key"],
                           filters=[["is_private", "=", 1],
                                    ["attached_to_doctype", "in", sorted({doctype for doctype, _ in parents})],
                                    ["attached_to_name", "in", sorted({name for _, name in parents})]],
                           or_filters=[["bizhub_source_key", "like", "opening:business_documents:%"],
                                       ["bizhub_source_key", "like", "opening:business_document_versions:%"]])
    originals = defaultdict(dict)
    for file in files:
        if (file["attached_to_doctype"], file["attached_to_name"]) not in parents:
            continue
        key = str(file.get("bizhub_source_key") or "").removeprefix("opening:")
        table, _, row_id = key.partition(":")
        if table not in {"business_documents", "business_document_versions"} or not row_id.isdecimal():
            continue
        row = await read_procurement_archive_original(erp, file, key, parents=parents)
        if row_id in originals[table] and originals[table][row_id] != row:
            raise LedgerError("采购原版本的迁移附件互相矛盾")
        originals[table][row_id] = row
    documents = [row for row in originals["business_documents"].values() if row.get("doc_type") == "procurement_batch"
                 and (row["id"] == target_id if target_id is not None else
                      row.get("source_kind") == "msg" and str(row.get("source_ref")) == message_ref)]
    if len(documents) > 1:
        raise LedgerError("同一采购来源有多个历史单据版本，须核对原单")
    if documents:
        document, = documents
        versions = [row for row in originals["business_document_versions"].values()
                    if row.get("document_id") == document["id"] and row.get("version") == document.get("current_version")
                    and row.get("version") is not None]
        if len(versions) == 1:
            version, = versions
            try:
                body = json.loads(version["body_snapshot_json"])
            except (KeyError, TypeError, ValueError) as exc:
                raise LedgerError("采购原版本的快照无法读取") from exc
            source = (body.get("source") or {}) if isinstance(body, dict) else {}
            if (not isinstance(source, dict) or source.get("kind") != document["source_kind"]
                    or str(source.get("ref")) != str(document["source_ref"])
                    or (body.get("document") or {}).get("doc_type") != "procurement_batch"):
                raise LedgerError("采购原版本的来源与单据不符")
            return document, version, body
        if len(versions) > 1:
            raise LedgerError("同一采购单有多个同版快照，须核对原单")
    if require_version:
        raise LedgerError("ERPNext 上有该消息的历史采购，但缺原版本，须核对原单")
    return None


async def purchase_source_snapshot(db, command):
    """Recover the current purchase version and its original rows by exact target or source."""

    from backend.kernel.runtime.public import row_refs

    _ = db
    target_id = command.target_document_id
    if target_id is None and command.source.kind != "msg":
        return {}, {}
    ledger = Ledger.open()
    try:
        if target_id is None:
            archived = await read_migrated_purchase_version(ledger.erp, command.source.ref, require_version=True)
        else:
            files = await ledger.erp.list("File", fields=["attached_to_doctype", "attached_to_name"], filters=[
                ["is_private", "=", 1], ["bizhub_source_key", "=", f"opening:business_documents:{int(target_id)}"],
                ["attached_to_doctype", "in", ["Purchase Invoice", "Purchase Receipt", "Purchase Order"]],
            ], live=True)
            parents = {(file["attached_to_doctype"], file["attached_to_name"]) for file in files}
            if not parents or command.doc_type != "procurement_batch":
                raise LedgerError("找不到指定的原采购单")
            for doctype, name in parents:
                if (await ledger.erp.get(doctype, name)).get("docstatus") != 1:
                    raise LedgerError("指定采购单关联的 ERPNext 单据未提交或已作废")
            archived = await _purchase_version_on_parents(ledger.erp, parents, target_id=int(target_id))
        if archived is None:
            return {}, {}
        document, version, body = archived
        if document.get("docstatus") != 1 or version.get("docstatus") != 1:
            raise LedgerError("原采购版本已作废，请先核对原单")
        original_rows = {}
        for table, row_id in row_refs(body):
            if table == "procurements":
                original = await migrated_purchase_record(ledger.erp, row_id)
                if original is None and target_id is not None:
                    raise LedgerError(f"指定采购单缺少原行 {row_id}")
                if original is not None:
                    original_rows[row_id] = original
        return body, original_rows
    finally:
        await ledger.close()


async def purchase_source_rows(db, command, owner, *, snapshot=None):
    """Read the frozen document version for this source and recover its row identities."""

    body, original_rows = snapshot if snapshot is not None else await purchase_source_snapshot(db, command)
    rows = body.get("rows") or {}
    legacy = {key: row_id for key, (row_id, _line) in owner.snapshot_purchase_rows(body, original_rows).items()}
    return rows, legacy


async def plan_direct_purchase(db, command, lines, prior_rows, legacy_keys, *, basis, expense_only=()):
    """Translate normalized lines and recover the effective identities for this source."""
    from backend.kernel.runtime.public import source_document_ref
    from .procurement_receipt_service import MATERIAL_INVENTORY_INBOUND_EFFECT

    prefix = source_document_ref(command.doc_type, command.source.kind, command.source.ref) + ":"
    prior = ledger_identities(prior_rows)
    legacy = {key: legacy_line_identity(row_id) for key, row_id in legacy_keys.items()}
    ledger = Ledger.open()
    try:
        current = set()
        for doctype in ("Purchase Invoice", "Purchase Order", "Purchase Receipt"):
            rows = await ledger.erp.list(doctype, fields=["bizhub_source_key"], filters=[
                ["docstatus", "=", 1], ["bizhub_source_key", "like", prefix + "%"],
            ])
            current.update(identity for row in rows
                           if (identity := identity_of(row.get("bizhub_source_key") or "")).startswith(prefix)
                           and (doctype != "Purchase Receipt" or not identity.endswith("/receipt")))
        for identity in sorted(set(prior.values()) | set(legacy.values())):
            if identity not in current and await ledger.current_line(identity) is not None:
                current.add(identity)

        wanted = []
        for line in lines:
            key = str(line["line_key"])
            identity = prior.get(key) or (
                legacy[key] if key in legacy and legacy[key] in current else
                line_identity(command.doc_type, command.source.kind, command.source.ref, key)
            )
            spec = await purchase_line(db, line)
            received = {}
            if key not in expense_only:
                if spec.received_date:
                    received["date"] = spec.received_date.isoformat()
                if line.get("inventory_effect") == MATERIAL_INVENTORY_INBOUND_EFFECT:
                    items = await ledger.erp.list("Item", fields=["name", "is_stock_item"],
                                                  filters=[["name", "=", spec.item_code]])
                    if items and int(items[0].get("is_stock_item") or 0):
                        item = await ledger.erp.get("Item", spec.item_code)
                        received.setdefault("date", spec.posting_date.isoformat())
                        for defaults in item.get("item_defaults") or ():
                            if defaults["company"] == ledger.config.company and defaults.get("default_warehouse"):
                                received["warehouse"] = defaults["default_warehouse"]
                                break
            wanted.append({
                "source_key": identity, "supplier": spec.supplier, "item_code": spec.item_code,
                "item_name": spec.item_name, "qty": spec.quantity or "1", "uom": spec.uom,
                "amount": spec.amount, "stated_rate": spec.unit_price or None,
                "posting_date": spec.posting_date.isoformat(), "bill_date": spec.bill_date.isoformat(),
                "entity": spec.entity, "description": spec.description,
                # 明确入库的库存货品没有另记到货日时，使用这次入库事件的业务日期。
                **({"received": received} if received else {}),
            })
    finally:
        await ledger.close()
    identities = {line["source_key"] for line in wanted}
    known = current | set(prior.values()) | set(legacy.values())
    return {"lines": wanted, "retire": sorted(known - identities), "basis": basis}, current


async def direct_purchase_invoice(ledger, identity: str) -> str:
    row = await ledger.current("Purchase Invoice", identity)
    if not row:
        raise LedgerError("要挂的采购行没有有效应付单，请先核对原采购单")
    return str(row["name"])


async def match_direct_purchase(rule, business_date, lines, *, evidence_note, hint_text=""):
    """Compare complete source batches using the existing purchase duplicate rule."""
    from backend.kernel.runtime.public import FormalDocument, decide_existing_document, document_catalog, parse_line_ref

    if not lines or any(line["amount"] is None for line in lines):
        return None, ()
    ledger = Ledger.open()
    try:
        rows = await ledger.erp.list("Purchase Invoice", fields=[
            "name", "bizhub_source_key", "supplier", "grand_total", "creation", "is_return",
            "`tabPurchase Invoice Item`.item_code as item_code",
        ], filters=[["docstatus", "=", 1], ["posting_date", "=", business_date.isoformat()]],
            order_by="creation asc, name asc")
    finally:
        await ledger.close()
    groups = {}
    for row in rows:
        if not row.get("name") or row.get("is_return"):
            continue
        try:
            ref = parse_line_ref(identity_of(row.get("bizhub_source_key") or ""))
        except ValueError:
            continue
        if ref.legacy or ref.name != rule.record_type or not ref.source_ref or not ref.line_key:
            continue
        groups.setdefault((ref.source_kind, ref.source_ref), []).append(row)
    batches = list(groups.values())
    # 使用账本上的供应方和货号，让采购的原查重规则比同一套身份。
    def rows_for_match(rows, amount_field):
        return tuple({"supplier": row["supplier"], "item_name": row["item_code"],
                      "total_amount": row[amount_field]} for row in rows)

    match = decide_existing_document(
        rule=rule, catalog=document_catalog().existing_document_catalog(),
        rows=rows_for_match(lines, "amount"), identifiers=(), business_date=business_date,
        documents=[FormalDocument(rule.relation_type, rule.record_type, index, business_date,
                                  rows=rows_for_match(batch, "grand_total"))
                   for index, batch in enumerate(batches, 1)],
        hint_text=hint_text, allow_same_source=False,
    )
    if match.outcome == "supplement" and match.basis == "exact_lines":
        return match, tuple(row["name"] for row in batches[match.document.document_id - 1])
    observed_keys = {(line["supplier"], line["item_code"]) for line in lines}
    related = [batch for batch in batches
               if any((row["supplier"], row["item_code"]) in observed_keys for row in batch)]
    if related:
        # 后续另一笔同品采购可能变成最新候选。已挂的消息仍沿用第一次挂到的原单。
        ledger = Ledger.open()
        try:
            for batch in related:
                if evidence_note in await ledger.erp.document_comments("Purchase Invoice", batch[0]["name"]):
                    return None, tuple(row["name"] for row in batch)
        finally:
            await ledger.close()
    return match, ()


_CANDIDATE_FIELDS = ["name", "supplier", "posting_date", "bill_date", "outstanding_amount",
                     "bizhub_source_key", "bizhub_source_message", "creation", "amended_from", "remarks",
                     "`tabPurchase Invoice Item`.bizhub_line_key as item_source_key", *_item_fields("Purchase Invoice")]


async def read_ledger_line_candidates(db: AsyncSession, *, filters: Mapping[str, Any], limit: int) -> dict[str, Any]:
    """读单认原采购单的候选：从账本里有效的应付单（和金额未定的采购订单）里找。

    认的筛选和原来一样：明细号（老行）或行引用、供应方、业务日（或活动窗口、某日或之前）、金额区间、物料、
    来源消息、数量、单位（单位名或单位号；数量单位在截条数之前核）。候选带 ``line_ref``（通用单据行引用），切换前的老行另带原来的整数号 ``procurement_id``。
    """

    from datetime import timedelta

    from backend.kernel.runtime.public import legacy_row_ref, parse_line_ref, source_document_ref
    from backend.modules.platform.operations.public import source_key_patterns

    flt: list[list[Any]] = [["docstatus", "=", 1], ["is_return", "=", 0]]
    ref = str(filters.get("line_ref") or "")
    if not ref and filters.get("procurement_id") is not None:
        ref = legacy_row_ref("procurements", int(filters["procurement_id"]))
    if ref:
        parse_line_ref(ref)
    if filters.get("supplier_party_id") is not None:
        flt.append(["supplier", "=", await party_name(db, filters["supplier_party_id"])])
    material_id = filters.get("material_item_id")
    material = f"BH-M-{int(material_id)}" if material_id is not None else None
    date_bounds = []
    day = filters.get("business_date")
    if day is not None:
        window = filters.get("activity_window_days")
        low = day - timedelta(days=int(window)) if window is not None else day
        date_bounds.extend([(">=", low.isoformat()), ("<=", day.isoformat())])
    if filters.get("latest_on_or_before_date") is not None:
        date_bounds.append(("<=", filters["latest_on_or_before_date"].isoformat()))
    amount_range = filters.get("total_amount_between")
    source_message = str(filters.get("source_message_id") or "").strip()
    if source_message and not source_message.isdecimal():
        from backend.modules.platform.source_ingress.public import message_store

        message = await message_store.find_by_source_message_id(source_message)
        if message is None:
            return {"relation_type": "procurement", "next_before_procurement_id": None, "candidates": []}
        source_message = str(message.id)
    source_prefix = f"{source_document_ref('procurement_batch', 'msg', source_message)}:" if source_message else ""
    ref_filters = [["bizhub_source_key", "like", pattern] for pattern in source_key_patterns(ref)] if ref else None
    key_filters = [["bizhub_source_key", "like", f"{source_prefix}%"]] if source_prefix else ref_filters
    # 金额未定的采购记成采购订单（不进账）：没给金额条件时一起认，日期看下单日。
    order_flt = None
    if amount_range is None and not filters.get("payable_only"):
        order_flt = [condition for condition in flt if condition[0] != "is_return"]
        order_flt += [["transaction_date", operator, day] for operator, day in date_bounds]
    ledger = Ledger.open()
    try:
        from backend.modules.platform.operations.public import allocation_index, with_tax_fields
        taxed = await allocation_index(ledger.erp, "Purchase Invoice")
        # 搬迁单保留的业务日期在过账日，照抄期的单在供应方单据日。两组按同一实际业务日期筛选。
        invoice_scopes = ([[]] if not date_bounds else [
            [["bill_date", operator, day] for operator, day in date_bounds],
            [["bill_date", "is", "not set"], *[["posting_date", operator, day] for operator, day in date_bounds]],
        ])
        invoice_keys = ([*key_filters, ["bizhub_source_message", "=", source_message]]
                        if source_message else key_filters)
        rows = [with_tax_fields(row, taxed) for scope in invoice_scopes
                for row in await ledger.erp.list("Purchase Invoice", fields=_CANDIDATE_FIELDS,
                                                 filters=flt + scope, or_filters=invoice_keys)]
        if order_flt is not None:
            rows += [{**row, "item_amount": None}
                     for row in await ledger.erp.list("Purchase Order", fields=[
                         "name", "supplier", "transaction_date", "bizhub_source_key", "creation", "amended_from",
                         *_item_fields("Purchase Order")],
                         filters=order_flt, or_filters=key_filters)]
    finally:
        await ledger.close()
    if ref:
        # 模糊式样会多查到：照旧认 ``<行引用>:…`` 的，搬迁单按身份认回这一行
        rows = [row for row in rows if (key := row.get("bizhub_source_key") or "").startswith(f"{ref}:") or identity_of(key) == ref]
    if source_message:
        # 来源键含 URL 编码，SQL 的 LIKE 会把百分号当通配符，再按原值核一次。
        rows = [row for row in rows if str(row.get("bizhub_source_message") or "") == source_message
                or (row.get("bizhub_source_key") or "").startswith(source_prefix)]
    # 整张单据先认到唯一原行，再筛货品、数量、单位和金额，避免多行单刚好某一行符合而认错原行。
    documents = defaultdict(list)
    for row in rows:
        if row.get("ledger_document_item"):
            documents[("transaction_date" in row, row["name"])].append(row)
    selected = []
    for lines in documents.values():
        line_ref = identity_of(lines[0].get("bizhub_source_key") or "")
        try:
            parsed = parse_line_ref(line_ref)
        except ValueError:
            continue
        if parsed.name != ("procurements" if parsed.legacy else "procurement_batch"):
            continue
        original_key = f"procurements:{parsed.number}" if parsed.legacy else line_ref
        tagged = [line for line in lines if line.get("item_source_key") == original_key]
        if not tagged and len(lines) == 1 and not lines[0].get("item_source_key"):
            # 采购原生写入每条来源行成一张单，较早的单没有明细来源键。
            tagged = lines
        if len(tagged) != 1:
            continue
        row = tagged[0]
        if material and row.get("item_code") != material:
            continue
        amount = row.get("item_amount")
        if amount_range is not None and (amount is None or not amount_range[0] <= Decimal(str(amount)) <= amount_range[1]):
            continue
        if len(lines) != 1:
            row = {**row, "outstanding_amount": None}
        selected.append((row, line_ref, parsed))
    unit = str(filters.get("unit") or "").strip()
    if not unit and filters.get("unit_id") is not None:
        unit = str(getattr(await entity_record(db, "unit", int(filters["unit_id"])), "display_name", "") or "")
    if filters.get("quantity") is not None or unit:
        # 数量、单位在截条数之前核：对的那张排在后面也认得到；单位对不上（含没记单位）的不当候选。
        from .procurement_settlement_service import _normalized_procurement_unit

        quantity = filters.get("quantity")

        def same_quantity(value: Any) -> bool:
            try:
                return value not in (None, "") and Decimal(str(value)) == Decimal(str(quantity))
            except ArithmeticError:
                return False

        selected = [(row, line_ref, parsed) for row, line_ref, parsed in selected
                if (quantity is None or same_quantity(line_quantity(row)["quantity"]))
                and (not unit or _normalized_procurement_unit(line_quantity(row)["unit"]) == _normalized_procurement_unit(unit))]
    selected.sort(key=lambda item: (ledger_business_day(item[0]) or date.min, item[0]["name"]), reverse=True)
    candidates = []
    for row, line_ref, parsed in selected:
        source_id = str(parsed.source_ref if parsed.source_kind == "msg" else row.get("bizhub_source_message") or "")
        candidates.append({
            "line_ref": line_ref,
            "procurement_id": parsed.number if parsed is not None and parsed.legacy else None,
            "business_date": ledger_business_day(row),
            "supplier": row.get("supplier"),
            "supplier_party_id": filters.get("supplier_party_id"),
            **line_quantity(row),
            "total_amount": row.get("item_amount"), "outstanding_amount": row.get("outstanding_amount"),
            "tax_invoice_no": row.get("bizhub_tax_invoice_no") or None, "ledger_document": row.get("name"),
            "ledger_document_item": row["ledger_document_item"],
            "source_wechat_message_id": int(source_id) if source_id.isdecimal() else None,
            "created_at": _created_at(row.get("creation")), "amended_from": row.get("amended_from"),
            "notes": row.get("remarks"), "item_name": row.get("item_name"),
        })
    return {"relation_type": "procurement", "next_before_procurement_id": None, "candidates": candidates[:limit],
            "truncated": len(candidates) > limit}


def _created_at(value: Any) -> datetime | None:
    return datetime.fromisoformat(str(value)) if value else None


async def load_supplier_card_projection(db: AsyncSession, *, party_id: int, year: int) -> dict[str, Any]:
    """跨业务往来方卡的采购金额与应付，直接读 ERPNext。"""
    supplier = await party_name(db, party_id)
    ledger = Ledger.open()
    try:
        totals = await ledger.supplier_payable(date.today())
        purchases = await ledger.erp.list("Purchase Invoice", fields=["grand_total"], filters=[
            ["docstatus", "=", 1], ["company", "=", ledger.config.company], ["supplier", "=", supplier],
            ["bill_date", ">=", date(year, 1, 1).isoformat()], ["bill_date", "<", date(year + 1, 1, 1).isoformat()],
        ])
    finally:
        await ledger.close()
    return {
        "payable_amount": totals.get(supplier, Decimal(0)),
        "purchase_amount": sum((Decimal(str(row["grand_total"] or 0)) for row in purchases), Decimal(0)),
    }


async def read_historical_allocation_documents(db: AsyncSession, kind: str) -> list[dict[str, Any]]:
    """旧 SQLite 单据挂接表已封存停用，返回空列表。"""
    _ = (db, kind)
    return []


async def received_vat_allocations(invoices) -> dict[int, list[dict[str, Any]]]:
    """按主体和票号读有效进项票挂接，归档的行号只用来标明来源。"""
    from backend.modules.platform.operations.public import invoice_key

    keys = {invoice_key(invoice): int(invoice.id) for invoice in invoices}
    if not keys:
        return {}
    ledger = Ledger.open()
    try:
        rows = await ledger.erp.list(
            "VAT Invoice",
            fields=["name", "invoice_no", "payer_entity",
                    "`tabVAT Invoice Allocation`.reference_doctype as reference_doctype",
                    "`tabVAT Invoice Allocation`.reference_name as reference_name",
                    "`tabVAT Invoice Allocation`.allocated_amount as allocated_amount"],
            filters=[["docstatus", "=", 1], ["direction", "=", "进项"],
                     ["company", "=", ledger.config.company],
                     ["invoice_no", "in", sorted({number for number, _ in keys})]],
            order_by="name asc",
        )
    finally:
        await ledger.close()
    allocations: dict[int, list[dict[str, Any]]] = {}
    for row in rows:
        invoice_id = keys.get((str(row["invoice_no"]), str(row["payer_entity"])))
        if invoice_id is not None and row.get("reference_doctype") == "Purchase Invoice":
            allocations.setdefault(invoice_id, []).append({
                "vat_invoice": row["name"],
                "purchase_invoice": row["reference_name"],
                "allocated_amount": Decimal(str(row["allocated_amount"] or 0)),
            })
    for items in allocations.values():
        items.sort(key=lambda row: (row["vat_invoice"], row["purchase_invoice"]))
    return allocations
