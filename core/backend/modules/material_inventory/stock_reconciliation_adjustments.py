"""统一更正入口的盘点更正单（ERPNext 盘点单）：新建、作废本入口建的（所有者 12-06）。

为什么要有：搬迁或录入留下的逐件器具或货品账面数量差额（如回库实称与账面移库量不符），按“搬迁、重盘不许先出再入”
的规矩不能记一出一入的假流水，统一新建一张 ERPNext 盘点单（purpose=Stock Reconciliation）只过数量差额、单价保持
当时结存估价不改，同时把更正原因同事务写进这张盘点单的自带评论，并在预览和回读里逐行给出“现账面 → 改成、差额”。

只能作废本入口建的盘点单（按来源身份前缀认），搬迁或盘点页建的盘点单不在这里作废；不原地改明细（改就作废重建）。

账上从没有过的货品（如员工台账有、正式站没建过的贵金属器具编号）按业务身份 ``item_kind + item_key`` 写，入口和正式写入
同一套货品身份（``material_policy().inventory_item``）在同一次请求里建货品和批次再盘点；现账面为 0 的行可以带
``valuation_rate``（所有者给的单价）。为什么：12-08 所有者定贵金属器具编号账按员工台账一次对齐并按核定克单价统一入账，
其中一批编号正式站从没建过货品，若干旧编号一直按 0 元挂着；原入口只认已有货品、单价只能沿用现值，做不了。
已有结存的行仍不许改单价（单价保持当时结存估价，只过数量差额）。
"""

from __future__ import annotations

import hashlib
import json
from collections import defaultdict
from collections.abc import Mapping
from contextvars import ContextVar
from datetime import date
from decimal import Decimal, InvalidOperation
from typing import Any

from backend.kernel.runtime.public import canonical_decimal_text, is_preview_only
from backend.modules.inventory.public.erpnext import InventoryLedger, batch_number, map_row, masters
from backend.modules.inventory.public.erpnext import warehouse as ledger_warehouse
from backend.modules.platform.evidence.public import BusinessEditError, DatasetSpec
from backend.modules.platform.operations.public import CORRECTION_SOURCE, LedgerError

from .policy import material_policy

_KEY_PREFIX = "bizhub:inventory_stock:reconciliation:"
_REMARKS_SOURCE = "统一更正入口"
_POSTING_TIME = "23:59:59"
_PREVIEWED: ContextVar[dict[str, dict[str, Any]] | None] = ContextVar("stock_reconciliation_previewed", default=None)

RECONCILIATION_FIELDS = {
    "posting_date": "date",
    "warehouse": "text",
    "reconciliation_items": "text",
    "remarks": "text",
}


def _plain_decimal(value: Decimal) -> str:
    return canonical_decimal_text(value, signed_zero=True)


def _signed_decimal(value: Decimal) -> str:
    text = _plain_decimal(abs(value))
    return f"+{text}" if value > 0 else f"-{text}" if value < 0 else "0"


def _parse_qty(value: Any, label: str) -> Decimal:
    try:
        qty = Decimal(str(value).strip())
    except (InvalidOperation, ValueError, AttributeError):
        raise BusinessEditError(f"{label}必须是有效数字") from None
    if isinstance(value, bool) or not qty.is_finite() or qty < 0:
        raise BusinessEditError(f"{label}必须是大于或等于 0 的有效数字")
    return qty


def _preview_fields(current_qty: Decimal, target_qty: Decimal) -> dict[str, str]:
    delta = target_qty - current_qty
    current_text = _plain_decimal(current_qty)
    target_text = _plain_decimal(target_qty)
    diff_text = _signed_decimal(delta)
    return {
        "current_qty": current_text,
        "qty": target_text,
        "difference": diff_text,
        "preview": f"现账面 {current_text} → 改成 {target_text}，差额 {diff_text}",
    }


def normalize_reconciliation_items(value: Any) -> list[dict[str, Any]]:
    """盘点更正明细：``[{item_code, batch_no?, qty}]``，经现场对账后附 ``current_qty / difference / preview``。"""
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            raise BusinessEditError("盘点明细要写成清单：每行包含 item_code、可选 batch_no 和改成的数量 qty") from None
    if not isinstance(value, (list, tuple)) or not value:
        raise BusinessEditError("请至少填写一行盘点更正明细")
    out: list[dict[str, Any]] = []
    seen: set[tuple[str, str]] = set()
    for row in value:
        if not isinstance(row, Mapping):
            raise BusinessEditError("盘点明细每行都应包含 item_code 和 qty")
        item_code = str(row.get("item_code") or "").strip()
        item_kind = str(row.get("item_kind") or "").strip()
        item_key = str(row.get("item_key") or "").strip()
        if bool(item_kind) != bool(item_key):
            raise BusinessEditError("按业务身份写的行要同时填写 item_kind 和 item_key")
        if not item_code and not item_kind:
            raise BusinessEditError("盘点明细每一行都要填写货品编码 item_code，或账上还没有的货品写 item_kind 和 item_key")
        batch_no = str(row.get("batch_no") or "").strip()
        slot = (item_code, batch_no) if item_code else (item_kind, item_key)
        if slot in seen:
            raise BusinessEditError(f"同一张盘点更正单里货品 {item_code or item_key} 批次 {batch_no or '（无批次）'} 重复了")
        seen.add(slot)
        if row.get("qty") in (None, ""):
            raise BusinessEditError(f"请填写 {batch_no or item_code} 改成的数量 qty")
        target_qty = _parse_qty(row["qty"], f"{batch_no or item_code or item_key} 改成的数量")
        line: dict[str, Any] = {"item_code": item_code} if item_code else {}
        if item_kind:
            line.update({"item_kind": item_kind, "item_key": item_key})
        if batch_no:
            line["batch_no"] = batch_no
        if row.get("valuation_rate") not in (None, ""):
            rate = _parse_qty(row["valuation_rate"], f"{batch_no or item_code or item_key} 的单价")
            if rate <= 0:
                raise BusinessEditError(f"{batch_no or item_code or item_key} 的单价要大于 0")
            line["valuation_rate"] = _plain_decimal(rate)
        if row.get("current_qty") not in (None, ""):
            current_qty = _parse_qty(row["current_qty"], f"{batch_no or item_code} 现账面数量")
            if target_qty == current_qty:
                raise BusinessEditError(f"{batch_no or item_code} 现账面已是 {_plain_decimal(current_qty)}，数量没有变化")
            line.update(_preview_fields(current_qty, target_qty))
        else:
            line["qty"] = _plain_decimal(target_qty)
        out.append(line)
    return out


async def _new_item_rows(db: Any, ledger: InventoryLedger, warehouse: str, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """按业务身份写的行 → 补上货品编码、批号，返回同一次请求要先建的货品、批次（已有的原样跳过）。

    货品身份、批号规则和正式写入共用（``inventory_item``、``map_row``、``batch_number``、``masters``），不另起命名。"""
    settings = await ledger.read_warehouse_settings()
    actions: dict[tuple[str, str], dict[str, Any]] = {}
    for row in rows:
        if not row.get("item_kind"):
            continue
        kind, key = row["item_kind"], row["item_key"]
        try:
            item = await material_policy().inventory_item(db, kind, key)
        except (LedgerError, ValueError) as exc:
            raise BusinessEditError(f"{key} 认不出正式货品身份：{exc}") from exc
        if not item:
            raise BusinessEditError(f"{key} 认不出正式货品身份")
        mapped = map_row({"kind": kind, "item": item}, settings)
        locations = [location for location in settings.get("warehouses", {}).get(kind, {})
                     if ledger_warehouse(settings, kind, location) == warehouse]
        if len(locations) != 1:
            raise BusinessEditError(f"仓库 {warehouse} 不是 {kind} 的唯一正式库位，不能按业务身份建账")
        batch = (batch_number({"kind": kind, "item": item, "location": locations[0]}, settings)
                 if kind in settings.get("batch_kinds", {}) else "")
        for field, value in (("item_code", mapped["item_code"]), ("batch_no", batch)):
            if row.get(field) and row[field] != value:
                raise BusinessEditError(f"{key} 的{'货品编码' if field == 'item_code' else '批号'}和业务身份对不上：{row[field]} / {value}")
        row["item_code"] = mapped["item_code"]
        if batch:
            row["batch_no"] = batch
        for action in masters({**mapped, "batch_no": batch}, ledger.config, settings):
            actions.setdefault((action["doctype"], action["name"]), action)
    return list(actions.values())


def _check_new_rate(row: Mapping[str, Any], current_qty: Decimal) -> None:
    """只有现账面为 0 的行能带单价：有结存的货品改单价就是重估，不归这个入口。"""
    if row.get("valuation_rate") and current_qty != 0:
        raise BusinessEditError(
            f"{row.get('batch_no') or row['item_code']} 现账面 {_plain_decimal(current_qty)}，不是 0，不能改单价")


async def _resolve_warehouse(ledger: InventoryLedger, raw_warehouse: str) -> str:
    rows = await ledger.erp.list(
        "Warehouse",
        fields=["name", "warehouse_name"],
        live=True,
        filters=[["company", "=", ledger.config.company], ["disabled", "=", 0], ["is_group", "=", 0]],
        or_filters=[["name", "=", raw_warehouse], ["warehouse_name", "=", raw_warehouse]],
    )
    exact = [row["name"] for row in rows if row.get("name") == raw_warehouse]
    if len(exact) == 1:
        return str(exact[0])
    by_label = [row["name"] for row in rows if row.get("warehouse_name") == raw_warehouse]
    if len(by_label) == 1:
        return str(by_label[0])
    raise BusinessEditError(f"找不到唯一的有效末级仓库：{raw_warehouse}")


async def _load_warehouse_balances(
    ledger: InventoryLedger, warehouse: str, posting_date: str, *, need_batches: bool
) -> tuple[dict[tuple[str, str], Decimal], dict[tuple[str, str], Decimal], dict[str, Decimal]]:
    raw_items = await ledger.erp.read_method(
        "erpnext.stock.doctype.stock_reconciliation.stock_reconciliation.get_items",
        warehouse=warehouse, posting_date=posting_date, posting_time=_POSTING_TIME, company=ledger.config.company,
    )
    if not isinstance(raw_items, list):
        raise BusinessEditError("读取仓库当时结存失败，请重试")
    qtys: dict[tuple[str, str], Decimal] = defaultdict(Decimal)
    rates: dict[tuple[str, str], Decimal] = {}
    item_rates: dict[str, Decimal] = {}
    for row in raw_items:
        code = str(row.get("item_code") or "")
        batch = str(row.get("batch_no") or "")
        if not code:
            continue
        qtys[code, batch] += Decimal(str(row.get("qty") or 0))
        if row.get("valuation_rate") is not None:
            rate = Decimal(str(row["valuation_rate"]))
            rates[code, batch] = rate
            item_rates.setdefault(code, rate)
    if need_batches:
        batch_rows = await ledger.erp.call(
            "erpnext.stock.doctype.batch.batch.get_batch_qty",
            live=True, warehouse=warehouse, posting_date=posting_date, posting_time=_POSTING_TIME,
            for_stock_levels=True, consider_negative_batches=True, ignore_reserved_stock=True,
            do_not_check_future_batches=True,
        )
        if isinstance(batch_rows, list):
            batch_qtys: dict[str, Decimal] = defaultdict(Decimal)
            for row in batch_rows:
                if row.get("batch_no"):
                    batch_qtys[str(row["batch_no"])] += Decimal(str(row.get("qty") or 0))
            for (code, batch) in list(qtys):
                if batch and batch in batch_qtys:
                    qtys[code, batch] = batch_qtys[batch]
            # 也在 qtys 之外保留按批号查到的余量（供 get_items 未拆批号时兜底）。
            for batch, qty in batch_qtys.items():
                qtys["__batch__", batch] = qty
    return qtys, rates, item_rates


async def _resolve_reconciliation_refs(db: Any, ref: Any, values: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    ref_text = str(ref or "").strip().removeprefix("Stock Reconciliation:").strip()
    if ref_text or not isinstance(values, Mapping) or not values:
        return ref_text, dict(values or {})
    out = dict(values)
    if "items" in out and "reconciliation_items" not in out:
        out["reconciliation_items"] = out.pop("items")
    if "reason" in out and "remarks" not in out:
        out["remarks"] = out.pop("reason")
    raw_date = str(out.get("posting_date") or "").strip()[:10]
    raw_warehouse = str(out.get("warehouse") or "").strip()
    if not raw_date or not raw_warehouse or "reconciliation_items" not in out:
        return ref_text, out
    try:
        posting = date.fromisoformat(raw_date).isoformat()
    except ValueError:
        raise BusinessEditError("盘点日期格式应为 YYYY-MM-DD") from None
    rows = normalize_reconciliation_items(out["reconciliation_items"])
    ledger = InventoryLedger(settings=material_policy().shadow_settings())
    try:
        warehouse = await _resolve_warehouse(ledger, raw_warehouse)
        await _new_item_rows(db, ledger, warehouse, rows)
        item_codes = sorted({row["item_code"] for row in rows})
        item_docs = {
            row["name"]: row for row in await ledger.erp.list(
                "Item",
                fields=["name", "item_name", "is_stock_item", "has_batch_no", "has_serial_no", "disabled"],
                filters=[["name", "in", item_codes]],
                live=True,
            )
        }
        batch_names = sorted({row["batch_no"] for row in rows if row.get("batch_no")})
        batch_docs = {
            row["name"]: row for row in await ledger.erp.list(
                "Batch", fields=["name", "item", "disabled"], filters=[["name", "in", batch_names]], live=True,
            )
        } if batch_names else {}
        for row in rows:
            item = item_docs.get(row["item_code"])
            if item is None and row.get("item_kind"):
                continue  # 账上还没有：同一次请求先建货品和批次
            if not item or int(item.get("disabled") or 0) or not int(item.get("is_stock_item") or 0):
                raise BusinessEditError(f"找不到有效的库存货品：{row['item_code']}")
            if int(item.get("has_serial_no") or 0):
                raise BusinessEditError(f"{row['item_code']} 按序列号管理，请到原生页面核对")
            has_batch = bool(int(item.get("has_batch_no") or 0))
            batch_no = row.get("batch_no") or ""
            if has_batch and not batch_no:
                raise BusinessEditError(f"{row['item_code']} 按批次管理，请填写批号 batch_no")
            if not has_batch and batch_no:
                raise BusinessEditError(f"{row['item_code']} 不按批次管理，请去掉 batch_no")
            if batch_no:
                batch_doc = batch_docs.get(batch_no)
                if batch_doc is None and row.get("item_kind"):
                    continue
                if not batch_doc or int(batch_doc.get("disabled") or 0) or batch_doc.get("item") != row["item_code"]:
                    raise BusinessEditError(f"批次 {batch_no} 不存在或不属于货品 {row['item_code']}")
        qtys, _rates, _item_rates = await _load_warehouse_balances(
            ledger, warehouse, posting, need_batches=bool(batch_names),
        )
        enriched = []
        for row in rows:
            code, batch = row["item_code"], row.get("batch_no") or ""
            current_qty = qtys.get((code, batch))
            if current_qty is None and batch:
                current_qty = qtys.get(("__batch__", batch), Decimal(0))
            if current_qty is None:
                current_qty = Decimal(0)
            target_qty = _parse_qty(row["qty"], f"{batch or code} 改成的数量")
            if target_qty == current_qty:
                raise BusinessEditError(f"{batch or code} 现账面已是 {_plain_decimal(current_qty)}，数量没有变化")
            _check_new_rate(row, current_qty)
            enriched.append({
                "item_code": code,
                **({"batch_no": batch} if batch else {}),
                **{field: row[field] for field in ("item_kind", "item_key", "valuation_rate") if row.get(field)},
                **_preview_fields(current_qty, target_qty),
            })
        out["posting_date"] = posting
        out["warehouse"] = warehouse
        out["reconciliation_items"] = enriched
        return ref_text, out
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await ledger.close()


async def _own_reconciliation(ledger: InventoryLedger, name: str) -> dict[str, Any] | None:
    rows = await ledger.erp.list(
        "Stock Reconciliation",
        fields=["name", "docstatus", "company", "purpose", "bizhub_source_key"],
        filters=[["name", "=", name], ["company", "=", ledger.config.company]],
        live=True,
    )
    if not rows or int(rows[0]["docstatus"]) != 1:
        return None
    if not str(rows[0].get("bizhub_source_key") or "").startswith(_KEY_PREFIX):
        return None
    return await ledger.erp.get("Stock Reconciliation", name, live=True)


async def _lines_of(ledger: InventoryLedger, doc: Mapping[str, Any]) -> list[dict[str, Any]]:
    bundle_names = {
        row[field]
        for row in doc.get("items") or ()
        for field in ("serial_and_batch_bundle", "current_serial_and_batch_bundle")
        if row.get(field) and not row.get("batch_no")
    }
    bundles = await ledger.stock_batch_entries(bundle_names) if bundle_names else {}
    out: list[dict[str, Any]] = []
    for row in doc.get("items") or ():
        batch_no = str(row.get("batch_no") or "").strip()
        if not batch_no:
            for field in ("serial_and_batch_bundle", "current_serial_and_batch_bundle"):
                # 不分批货品两栏都空：空栏直接跳过（以前拿空字典当键查，写后回读会报 unhashable type: 'dict'）。
                found = bundles.get(row[field]) if row.get(field) else None
                if found and len(found) == 1:
                    batch_no = next(iter(found))
                    break
        current_qty = Decimal(str(row.get("current_qty") or 0))
        target_qty = Decimal(str(row.get("qty") or 0))
        line: dict[str, Any] = {"item_code": str(row.get("item_code") or "")}
        if batch_no:
            line["batch_no"] = batch_no
        line.update(_preview_fields(current_qty, target_qty))
        out.append(line)
    return out


class ReconciliationReader:
    table = "erp_stock_reconciliation"
    header_model = None
    fields = RECONCILIATION_FIELDS

    def field_kind(self, name: str) -> str:
        return self.fields[name]

    async def __call__(self, db: Any, ref: Any, *, fresh: bool = False) -> dict[str, Any] | None:
        _ = (db, fresh)
        ref_text = str(ref or "").strip().removeprefix("Stock Reconciliation:").strip()
        if is_preview_only() and ref_text in (_PREVIEWED.get() or {}):
            return dict(_PREVIEWED.get()[ref_text])
        ledger = InventoryLedger(settings=material_policy().shadow_settings())
        try:
            doc = await _own_reconciliation(ledger, ref_text)
            if doc is None:
                return None
            warehouses = {str(row.get("warehouse") or "") for row in doc.get("items") or () if row.get("warehouse")}
            comments = await ledger.reconciliation_comments_latest_first(doc["name"])
            return {
                "posting_date": str(doc.get("posting_date") or "")[:10],
                "warehouse": next(iter(warehouses), ""),
                "reconciliation_items": await _lines_of(ledger, doc),
                "remarks": InventoryLedger.latest_reconciliation_remarks(comments, source=_REMARKS_SOURCE),
            }
        finally:
            await ledger.close()


async def _create_reconciliation(db: Any, values: dict[str, Any], *, reason: str, actor: str) -> str:
    reason_text = str(reason or "").strip()
    remarks_text = str(values.get("remarks") or "").strip()
    if not remarks_text and not reason_text:
        raise BusinessEditError("请填写盘点更正原因")
    lines = normalize_reconciliation_items(values.get("reconciliation_items"))
    posting = str(values["posting_date"])[:10]
    warehouse = str(values["warehouse"]).strip()
    preview = is_preview_only()

    ledger = InventoryLedger(settings=material_policy().shadow_settings())
    try:
        new_masters = await _new_item_rows(db, ledger, warehouse, lines)
        qtys, rates, item_rates = await _load_warehouse_balances(
            ledger, warehouse, posting, need_batches=any(row.get("batch_no") for row in lines),
        )
        item_docs = []
        for row in lines:
            code, batch = row["item_code"], row.get("batch_no") or ""
            current_qty = qtys.get((code, batch))
            if current_qty is None and batch:
                current_qty = qtys.get(("__batch__", batch), Decimal(0))
            _check_new_rate(row, current_qty or Decimal(0))
            current_rate = rates.get((code, batch))
            if current_rate is None:
                current_rate = item_rates.get(code)
            if current_rate is None:
                sle = await ledger.erp.list(
                    "Stock Ledger Entry",
                    fields=["valuation_rate"],
                    filters=[
                        ["company", "=", ledger.config.company],
                        ["item_code", "=", code],
                        ["warehouse", "=", warehouse],
                        ["posting_date", "<=", posting],
                        ["is_cancelled", "=", 0],
                    ],
                    order_by="posting_date desc, posting_time desc, creation desc",
                    live=True,
                )
                if sle and sle[0].get("valuation_rate") is not None:
                    current_rate = Decimal(str(sle[0]["valuation_rate"]))
            given_rate = row.get("valuation_rate")
            zero_valued = not given_rate and current_rate is not None and current_rate == 0
            # 单价保持当时结存估价不改：有估价的交 ERPNext 按过账时刻现值写入，只过数量差额。
            # 现账面为 0 的行带了所有者给的单价，就按那个单价入账（见模块说明）。
            item_doc: dict[str, Any] = {
                "item_code": code,
                "warehouse": warehouse,
                "qty": float(Decimal(row["qty"])),
                "allow_zero_valuation_rate": 1 if zero_valued else 0,
                **({"valuation_rate": 0} if zero_valued else {}),
                **({"valuation_rate": float(Decimal(given_rate))} if given_rate else {}),
                **({"batch_no": batch, "use_serial_batch_fields": 1} if batch else {}),
            }
            item_docs.append(item_doc)

        content = {
            "posting_date": posting,
            "warehouse": warehouse,
            "items": [{"item_code": r["item_code"], "batch_no": r.get("batch_no", ""), "qty": r["qty"],
                       **({"valuation_rate": r["valuation_rate"]} if r.get("valuation_rate") else {})} for r in lines],
        }
        key = _KEY_PREFIX + hashlib.sha256(
            json.dumps(content, sort_keys=True, ensure_ascii=False).encode("utf-8")
        ).hexdigest()[:24]
        note_body = remarks_text or reason_text
        note = InventoryLedger.reconciliation_remarks_note(
            note_body, source=_REMARKS_SOURCE, actor=actor, reason=reason_text or note_body,
        )
        doc = {
            "company": ledger.config.company,
            "purpose": "Stock Reconciliation",
            "posting_date": posting,
            "posting_time": _POSTING_TIME,
            "set_posting_time": 1,
            # 来源写“更正”：公司动态据此把它放进补记，不当成盘点那天的真盘点。
            "bizhub_source": CORRECTION_SOURCE,
            "bizhub_source_key": key,
            "items": item_docs,
        }
        result = await ledger.erp.apply([
            *new_masters,
            {"ref": "reconciliation", "op": "submit", "doctype": "Stock Reconciliation", "doc": doc},
            {"op": "comment", "doctype": "Stock Reconciliation", "name": "$reconciliation", "note": note},
        ], preview=preview)
        name = str((result.get("created") or {}).get("reconciliation") or "")
        if not name:
            raise BusinessEditError("ERPNext 没有返回新建的盘点单号")
        if not preview:
            submitted = await ledger.erp.get("Stock Reconciliation", name, live=True)
            comments = await ledger.erp.document_comments("Stock Reconciliation", name)
            if submitted.get("docstatus") != 1 or note not in comments:
                raise BusinessEditError(f"盘点单 {name} 提交或评论回读不一致，请核对")
            for row in submitted.get("items") or ():
                if Decimal(str(row.get("current_qty") or 0)) > 0 and Decimal(str(row.get("qty") or 0)) > 0:
                    before_rate = Decimal(str(row.get("current_valuation_rate") or 0))
                    after_rate = Decimal(str(row.get("valuation_rate") or 0))
                    if abs(after_rate - before_rate) > Decimal("0.000001"):
                        raise BusinessEditError(f"盘点单 {name} 的单价发生变化，已阻断，请核对库存估价")
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await ledger.close()

    if preview:
        _PREVIEWED.set({
            **(_PREVIEWED.get() or {}),
            name: {
                "posting_date": posting,
                "warehouse": warehouse,
                "reconciliation_items": lines,
                "remarks": note_body,
            },
        })
    return name


async def _void_reconciliation(db: Any, ref: Any, *, reason: str, actor: str) -> None:
    _ = db
    ledger = InventoryLedger(settings=material_policy().shadow_settings())
    try:
        doc = await _own_reconciliation(ledger, str(ref or "").strip().removeprefix("Stock Reconciliation:").strip())
        if doc is None:
            raise BusinessEditError("只能作废本入口建的、还有效的盘点更正单")
        target = {"doctype": "Stock Reconciliation", "name": doc["name"]}
        await ledger.erp.apply([
            {"op": "cancel", **target, "require_active": True, "expected_modified": str(doc.get("modified") or "")},
            {"op": "comment", **target, "note": f"{actor}（{reason}）：作废盘点更正单"},
        ], preview=is_preview_only())
    except LedgerError as exc:
        raise BusinessEditError(str(exc)) from exc
    finally:
        await ledger.close()


def stock_reconciliation_dataset() -> DatasetSpec:
    return DatasetSpec(
        key="inventory_stock.reconciliation",
        rows=ReconciliationReader(),
        row_prefix=ReconciliationReader.table,
        ref_rows=True,
        allowed_fields=frozenset(),
        create_fields=frozenset(RECONCILIATION_FIELDS),
        create_required_fields=frozenset({"posting_date", "warehouse", "reconciliation_items"}),
        field_kinds=RECONCILIATION_FIELDS,
        row_field_kinds={
            # item_kind/item_key/valuation_rate 只用于账上还没有的货品先建货品、定首次单价，
            # 建好后单据行只有货品编码和 ERPNext 自算的估价，回读不比这三栏。
            "reconciliation_items": {
                "current_qty": "number", "qty": "number", "difference": "number",
                "item_kind": "input", "item_key": "input", "valuation_rate": "input",
            },
        },
        field_labels_zh={
            "posting_date": "盘点日期",
            "warehouse": "仓库",
            "reconciliation_items": "盘点更正明细（现账面 → 改成、差额）",
            "remarks": "更正说明",
        },
        resolve_refs=_resolve_reconciliation_refs,
        owner_create=_create_reconciliation,
        owner_void=_void_reconciliation,
        allow_manual_create=True,
        label_zh="库存盘点更正单（ERPNext 盘点单）",
        write_permissions=("inventory.write",),
        risk_label="新建一张 ERPNext 盘点单（purpose=Stock Reconciliation）：单价保持当时结存估价不改，只过数量差额，原因同事务写进单据评论；只能作废本入口建的盘点单。",
        agent_hint="新建：posting_date、warehouse（ERPNext 仓库名或简称）、reconciliation_items=[{item_code, batch_no, qty}]、可选 remarks（默认取本次依据原因）。"
                   "账上还没有的货品写 {item_kind, item_key, qty}（身份同已有同类货品说明里的 identity，如 platinum 的 lid|A|||A618），同一次请求先建货品和批次；"
                   "现账面为 0 的行可带 valuation_rate（所有者给的单价），有结存的行不能改单价。"
                   "预览返回每行“现账面 → 改成、差额”，单价保持当时结存估价不改，原因写进盘点单评论。作废：行号写本入口建的盘点单号。",
    )


__all__ = ["normalize_reconciliation_items", "stock_reconciliation_dataset"]
