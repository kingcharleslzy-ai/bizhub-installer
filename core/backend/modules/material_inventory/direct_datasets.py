"""统一更正入口按 ERPNext 原生凭证号改库存凭证、盘点单、退货发货单（委外订单、收货单提示到原生页修订）。"""

from decimal import Decimal, InvalidOperation

from backend.modules.inventory.public.erpnext import InventoryLedger, NAMESPACE
from backend.modules.platform.evidence.public import BusinessEditError, NativeDocument

_SUBCONTRACTING_TYPES = ("Subcontracting Order", "Subcontracting Receipt")
_AMENDABLE_TYPES = ("Stock Entry", "Stock Reconciliation", "Delivery Note")
_CHILD_FIELDS = {
    "Stock Entry": ("item_code", "s_warehouse", "t_warehouse", "qty", "uom", "stock_uom", "conversion_factor",
                    "basic_rate", "set_basic_rate_manually", "allow_zero_valuation_rate", "is_finished_item", "expense_account"),
    "Stock Reconciliation": ("item_code", "warehouse", "qty", "valuation_rate"),
    "Delivery Note": ("item_code", "warehouse", "qty", "uom", "conversion_factor", "rate", "dn_detail", "against_sales_order",
                      "so_detail", "allow_zero_valuation_rate"),
}
_COMMON_CHILD_FIELDS = ("batch_no", "serial_no", "use_serial_batch_fields", "bizhub_line_key")
_EDITABLE = frozenset({"qty", "batch_no", "warehouse", "s_warehouse", "t_warehouse"})
_REMARKS_SOURCE = "统一更正入口"


async def _stock_document(erp, ref, *, doctype=None):
    """这张有效的库存凭证（作废＋修订过的原单号由统一入口先顺修订链认成现单号，这里只认有效单）。"""
    ledger = InventoryLedger(erp=erp)
    for doctype in (doctype,) if doctype else (*_AMENDABLE_TYPES, *_SUBCONTRACTING_TYPES):
        name = str(ref)
        if name:
            rows = await ledger.erp.list(doctype, fields=["name", "docstatus"], live=True, filters=[
                ["company", "=", ledger.config.company], ["name", "=", name]])
            if not rows:
                continue
            if int(rows[0]["docstatus"]) == 1:
                doc = await ledger.erp.get(doctype, name, live=True)
                if doc.get("company") != ledger.config.company or doc.get("docstatus") != 1:
                    return None
                if doctype in _SUBCONTRACTING_TYPES:
                    return doc
                if doctype == "Stock Entry" and doc.get("subcontracting_order"):
                    order = await ledger.erp.get("Subcontracting Order", doc["subcontracting_order"], live=True)
                    if order.get("company") == ledger.config.company and order.get("docstatus") == 1:
                        return order
                    return None
                key = str(doc.get("bizhub_source_key") or "")
                if doctype == "Stock Reconciliation":
                    comments = await ledger.reconciliation_comments_latest_first(name)
                    return {**doc, "_bizhub_remarks": InventoryLedger.latest_reconciliation_remarks(comments, source=_REMARKS_SOURCE)}
                # 库存写口记的单（…:move:）和整库搬迁带来的单（opening:…）都能在这里更正：写入那一步原生作废＋修订，
                # 沿用原单的来源身份（搬迁单照搬迁的身份），挂着的销售单同一请求重开（11-29，片退货仓库更正查出）。
                if key.startswith((NAMESPACE + ":move:", "opening:")):
                    if doctype != "Delivery Note" or doc.get("is_return"):
                        return doc
                return None
            return None


def _values(doc):
    doctype = doc["doctype"]
    day = doc.get("posting_date") or doc.get("transaction_date")
    remarks = (
        {"remarks": InventoryLedger.latest_stock_remarks(doc.get("bizhub_correction_remarks"))}
        if doctype == "Stock Entry"
        else {"remarks": doc.get("_bizhub_remarks", "")}
        if doctype == "Stock Reconciliation"
        else {}
    )
    return {"posting_date": str(day)[:10],
        **remarks,
        "stock_items": [
        {"row": row["name"], **{key: row[key] for key in sorted(_EDITABLE) if key in row}}
        for row in doc["items"]]}


def _row_updates(value, doctype, original_items):
    if not isinstance(value, list) or not value:
        raise BusinessEditError("请填写要改的明细行")
    found = {row["name"]: row for row in original_items}
    allowed = _EDITABLE & set((*_CHILD_FIELDS[doctype], *_COMMON_CHILD_FIELDS))
    updates = {}
    for row in value:
        name = row.get("row") if isinstance(row, dict) else None
        if not name or name in updates or name not in found or set(row) - {"row", *allowed}:
            raise BusinessEditError("请用原凭证的明细行号，每行只列一次，并填写可改字段")
        patch = {key: row[key] for key in allowed if key in row}
        if "qty" in patch:
            try:
                qty = Decimal(str(patch["qty"]))
                minimum = qty >= 0 if doctype == "Stock Reconciliation" else qty < 0 if doctype == "Delivery Note" else qty > 0
                if not qty.is_finite() or not minimum:
                    raise InvalidOperation
            except (ValueError, InvalidOperation):
                raise BusinessEditError("数量无效，请按原凭证的方向填写，盘点可填零") from None
            patch["qty"] = float(qty)
        updates[name] = patch
    return updates


def _replacement(doctype, doc, patch, updates):
    # 为什么保留：运单号在运单栏（所有者 11-17 业务信息进正式栏），物流页按栏认单，重开不带就认不到。
    header = ("company", "posting_time", "stock_entry_type", "purpose", "customer", "is_return", "return_against",
              "remarks", "instructions", "expense_account", "cost_center", "supplier",
              "process_loss_qty", "bizhub_reported_loss_g", "bizhub_correction_remarks", "bizhub_stock_waybill")
    result = {key: doc[key] for key in header if key in doc}
    result.update(posting_date=patch.get("posting_date", doc["posting_date"]), set_posting_time=1)
    result["items"] = []
    for old in doc["items"]:
        row = {key: old[key] for key in (*_CHILD_FIELDS[doctype], *_COMMON_CHILD_FIELDS) if key in old}
        if old.get("serial_and_batch_bundle") and not row.get("batch_no"):
            raise BusinessEditError("凭证用了批次包，请在 ERPNext 原生页面修订")
        if doctype == "Stock Reconciliation" and old.get("allow_zero_valuation_rate"):
            row["allow_zero_valuation_rate"] = old["allow_zero_valuation_rate"]
        row.update(updates.get(old["name"], {}))
        if row.get("batch_no") or row.get("serial_no"):
            row["use_serial_batch_fields"] = 1
        result["items"].append(row)
    return result


async def _stock_plan(erp, doc, db, patch, *, reason, actor):
    from backend.modules.inventory.public.erpnext import follow_deliveries
    from backend.modules.sales_settlement.public import sales_money

    from .policy import material_policy

    doctype = doc["doctype"]
    if doctype in _SUBCONTRACTING_TYPES:
        label = "委外订单" if doctype == "Subcontracting Order" else "委外收货单"
        raise BusinessEditError(f"请在 ERPNext 原生{label} {doc['name']} 上修订")
    ledger = InventoryLedger(erp=erp, settings=material_policy().shadow_settings())
    edits = (patch or {}).get("stock_items")
    updates = _row_updates(edits, doctype, doc["items"]) if edits is not None else {}
    stock_changed = patch is None or str(patch.get("posting_date", doc["posting_date"])) != str(doc["posting_date"]) or any(
        any(value != row.get(field) for field, value in updates.get(row["name"], {}).items())
        for row in doc["items"])
    if patch and "remarks" in patch and doctype not in ("Stock Entry", "Stock Reconciliation"):
        raise BusinessEditError("只有库存凭证和盘点单可在这里改说明", code="field_not_allowed")
    if patch and "remarks" in patch and doctype == "Stock Reconciliation" and stock_changed:
        raise BusinessEditError("盘点单在这里请单独补说明；改数量或日期时更正理由会自动记入新单评论", code="field_not_allowed")
    if not stock_changed:
        if doctype == "Stock Reconciliation" and "remarks" in patch and not str(patch["remarks"] or "").strip():
            raise BusinessEditError("请填写盘点单的说明")
        if "remarks" not in patch or (patch["remarks"] or "") == _values(doc).get("remarks", ""):
            return [], doc
        actions = await ledger.stock_remarks_plan([doc], patch["remarks"], source=_REMARKS_SOURCE, actor=actor, reason=reason)
        if doctype == "Stock Reconciliation":
            return actions, {**doc, "_bizhub_remarks": patch["remarks"]}
        return actions, {**doc, **(actions[0]["values"] if actions else {})}

    if doctype == "Stock Reconciliation":
        key = str(doc.get("bizhub_source_key") or "")
        if key and not key.startswith((NAMESPACE + ":move:", "opening:")):
            raise BusinessEditError("这张盘点单只支持在这里补说明；改数量或作废请回原录入入口办理")

    missing = {row["serial_and_batch_bundle"] for row in doc["items"]
               if row.get("serial_and_batch_bundle") and not row.get("batch_no")}
    base_doc = doc
    if patch is not None and doctype == "Stock Entry" and missing:
        # A single batch can be carried into the native replacement as a batch number.
        batches = await ledger.stock_batch_entries(missing)
        if all(len(batches.get(name, ())) == 1 for name in missing):
            items = [{**row, "batch_no": next(iter(batches[row["serial_and_batch_bundle"]]))}
                     if row.get("serial_and_batch_bundle") in missing and not row.get("batch_no") else row
                     for row in doc["items"]]
            base_doc = {**doc, "items": items}
    replacement = _replacement(doctype, base_doc, patch, updates) if patch is not None else None
    stock_correction = None
    if replacement is not None and doctype == "Stock Entry":
        await ledger.check_stock_correction_after_reconciliation([doc], [replacement])
        stock_correction = dict(remarks=patch.get("remarks", reason), source=_REMARKS_SOURCE, actor=actor)
    with follow_deliveries(sales_money.delivery_follow(basis=reason, db=db)):
        actions, submitted = await ledger.stock_revision_plan(
            [(doctype, doc)], replacements=[(doctype, replacement)] if replacement is not None else [],
            reason=reason, stock_correction=stock_correction)
    if not submitted:
        return actions, doc
    after = submitted[0]["doc"]
    if len(after["items"]) != len(doc["items"]):
        raise BusinessEditError("修订后的明细行数与原库存凭证不一致，无法逐行核对")
    return actions, {**doc, **after, "items": [{**row, "name": old["name"]}
                                               for row, old in zip(after["items"], doc["items"], strict=True)]}


async def _apply_actions(erp, actions, *, preview):
    from .policy import material_policy

    ledger = InventoryLedger(erp=erp, settings=material_policy().shadow_settings())
    await ledger.apply_stock_correction(actions, preview=preview)


def stock_document():
    return NativeDocument(
        name="inventory_stock.entry", dataset_key="inventory_stock.entry", row_prefix="erp_inventory_stock",
        doctype="Stock Entry", label_zh="库存凭证（ERPNext）", write_permissions=("inventory.write",),
        fields={"posting_date": "date", "remarks": "text"},
        tables={"stock_items": {key: "number" if key == "qty" else "text" for key in sorted(_EDITABLE)}},
        labels={"posting_date": "过账日期", "stock_items": "明细（数量、批号、仓库）", "remarks": "更正说明"},
        load_document=_stock_document, project_values=_values, plan_actions=_stock_plan, apply_actions=_apply_actions,
        allow_void=True, prior_name_types=("Stock Entry", "Stock Reconciliation", "Delivery Note"), amendment_types=_AMENDABLE_TYPES,
        risk_label="只改说明在原库存凭证保存、在原盘点单补自带评论；数量等过账字段更正仍需核对并修订原凭证。",
        agent_hint="填写 ERPNext 库存凭证号或盘点单号。库存凭证和盘点单都可单独改说明（盘点单写自带评论，不作废原单）。明细按原单行号 row 填数量、批号和仓库。委外请在原生订单或收货单上修订。"
                   "改产出数量时，按业务来源和货品核对有效的 Stock Entry。读整单 items，核实有 t_warehouse 且无 s_warehouse 的产出行 name。"
                   '用 dataset_key="inventory_stock.entry"、row_key="erp_inventory_stock:<Stock Entry 单号>"、'
                   'patch={"stock_items":[{"row":"<产出行 name>","qty":<改后片数>}]} 调 request_owner_confirmation。',
    )
