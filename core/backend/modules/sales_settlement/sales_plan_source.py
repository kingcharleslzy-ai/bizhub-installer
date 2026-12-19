"""销售计划＝ERPNext 原生销售订单：微信、邮件等渠道共用一套（拿掉老库第 1 块，11-29）。

客户订单不论从哪个渠道来，都直接记成原生 ``Sales Order``，不再先记一张本地计划单：

- 写了客户订单号的：一个客户一个订单号一张订单（:func:`.plan_orders.order_identity`），一条计划是这张订单的一行，
  行按“订单行 + 交货批次”认（订单号 + 订单行 + 批次号在有效计划里唯一）。
- 没写订单号的（微信下单群这类）：一条计划一张订单，身份是计划的来源（:func:`.plan_orders.source_order_identity`）。
- 计划的来源（来源种类:来源编号）记在订单行的“来源明细键”（``bizhub_line_key``）上：一条微信消息是 ``msg:<消息号>``，
  一封邮件订单的一个交货批次是 ``mail:<邮件号>:<订单行>:<批次>``。同来源再送零写入，同来源内容变了就地更正；
  另一个来源带来同一订单行同一批次的，是补充证据（数量相同）或转人工。
- 已发、剩余用订单自带的已发量（发货单行挂订单行，``so_detail``），不另记关联。

写入、查找、读计划行都走这里，不按某一种渠道写死。
"""

from __future__ import annotations

from contextlib import nullcontext
from datetime import date
from decimal import Decimal
from types import SimpleNamespace
from typing import Any, Iterable, Mapping
from urllib.parse import unquote

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import PAGE_LINES_KEY, SourceKey, preview_only, record_canonical

from .policy import settlement_policy

LINE_FIELD = "bizhub_line_key"
# 计划行来源的种类（订单行来源明细键以它开头才是计划来源；整库搬迁带过来的键如 ``business_documents:…`` 不算）。
PLAN_SOURCE_KINDS = frozenset({"msg", "mail"})
# 计划行的可选字段：渠道给了才写（不写空值）。
#   order_line    订单行号：一张订单有几行（几种品项）时的行
#   batch_no      交货批次号：一行分几批交；订单号 + 订单行 + 批次号认一条计划
#   ordered_at    下单时间（渠道收到订单的时间）
PLAN_OPTIONAL_FIELDS = ("order_line", "batch_no", "ordered_at", "item_code")


def _iso(value: Any) -> str | None:
    return record_canonical("date", value)


def _positive(value: Any) -> int | None:
    try:
        parsed = int(value)
    except (TypeError, ValueError):
        return None
    return parsed if parsed > 0 else None


def _plan_line(payload: Mapping[str, Any]) -> dict[str, Any]:
    """一条计划行（交期、客户、货品、数量、单位、订单号和可选字段）。原单没写交期时按企业规则补，补不出沿用下单日。"""

    order_date = _iso(payload.get("business_date"))
    due = _iso(payload.get("requested_delivery_date"))
    note = None
    date_fields = {}
    if not due:
        ordered_at = payload.get("ordered_at")
        default_due, note = settlement_policy().default_plan_delivery_date(ordered_at) if ordered_at else (None, None)
        due = _iso(default_due) or order_date
        if due and order_date and order_date < due:
            date_fields["order_date"] = order_date
        note = note or "原计划交期未记，原生必填交期沿用下单日"
    line = {
        **date_fields,
        **({"delivery_date_note": note} if note else {}),
        "business_date": due,
        "customer_party_id": _positive(payload.get("customer_party_id")),
        "customer_name": str(payload.get("customer_name") or "").strip() or None,
        "product_name": str(payload.get("product_name") or "").strip() or None,
        "spec_hint": str(payload.get("spec_hint") or "").strip() or None,
        "planned_quantity": record_canonical(
            "number",
            payload.get("ordered_quantity_num") or payload.get("quantity_num")
            or payload.get("planned_quantity") or payload.get("quantity"),
        ),
        "planned_unit": str(payload.get("quantity_unit") or payload.get("unit") or payload.get("planned_unit") or "").strip()
        or None,
        "order_no": str(payload.get("order_no") or "").strip() or None,
        "unit_price": record_canonical("number", payload.get("unit_price") or 0),
        "closed": bool(payload.get("closed", False)),
    }
    for key in PLAN_OPTIONAL_FIELDS:
        value = str(payload.get(key) or "").strip()
        if value:
            line[key] = value
    return line


async def _normalized_lines(source: SourceKey, payload: Mapping[str, Any]) -> list[dict[str, Any]]:
    """一条来源的计划行：一页多行（邮件订单一封多批）每行带自己的来源明细键；没写交期又没下单时间的按来源消息时间补。"""

    from backend.modules.platform.source_ingress.public import message_store

    raw = [{**payload, **line} for line in (payload.get(PAGE_LINES_KEY) or [payload])]
    head = str(source.ref).split(":", 1)[0]
    if source.kind == "msg" and head.isdigit() and any(
            not _iso(line.get("requested_delivery_date")) and not line.get("ordered_at") for line in raw):
        message = await message_store.get_message(int(head))
        if message is not None and message.wechat_timestamp is not None:
            for line in raw:
                if not _iso(line.get("requested_delivery_date")) and not line.get("ordered_at"):
                    line["ordered_at"] = message.wechat_timestamp
    lines = [_plan_line(line) for line in raw]
    paged = bool(payload.get(PAGE_LINES_KEY))
    for index, line in enumerate(lines):
        line["line_source"] = (f"{source.kind}:{source.ref}:{line.get('order_line') or index + 1}:{line.get('batch_no') or 'line'}"
                               if paged else f"{source.kind}:{source.ref}")
    return lines


def _problem(lines: list[dict[str, Any]]) -> str | None:
    seen = set()
    party = lines[0].get("customer_party_id") if lines else None
    for line in lines:
        if line.get("customer_party_id") != party or not line.get("business_date") \
                or Decimal(str(line.get("planned_quantity") or 0)) < 0:
            return "sales_plan_line_invalid"
        identity = (line.get("order_no"), line.get("order_line"), line.get("batch_no"))
        if identity in seen:
            return "sales_plan_duplicate_line"
        seen.add(identity)
    return None if lines else "sales_plan_line_invalid"


def _identity_key(order_line: Any, batch_no: Any) -> tuple[str, str]:
    return str(order_line or "").strip(), str(batch_no or "").strip()


async def apply_sales_plan(
    db: AsyncSession,
    *,
    source: SourceKey,
    payload: Mapping[str, Any],
    actor: str,
    confirmed_correction: bool = False,
    supplement_of: str | None = None,
    dry_run: bool = False,
) -> dict[str, Any]:
    """一条计划记成原生销售订单；同来源重放零写入，同来源内容变了就地更正。

    订单号 + 订单行 + 批次号认一条计划：另一个来源（如客户改版后重发的订单）带来同一条计划时，读单模型看过
    同订单号下已有的计划、判定“这就是那张的补充证据”传 ``supplement_of``（订单号）：只核对那张订单还在、订单号、
    数量对得上，零写入；没这样判的转人工。``dry_run``：预览——ERPNext 只算不存。原生订单拦下（订单行对不上
    库存货品这类）不抛出，回 ``error`` 和 ``risk_code``，交调用方转人工。``confirmed_correction`` 保留给调用方
    传人工确认（同来源更正本来就照新内容改）。"""

    from backend.modules.platform.operations.public import LedgerError

    del confirmed_correction
    try:
        with preview_only() if dry_run else nullcontext():
            return await _apply(db, source=source, payload=dict(payload or {}), supplement_of=supplement_of)
    except LedgerError as exc:
        return {"created": 0, "skipped": 1, "status": "blocked", "error": str(exc), "document_id": None,
                "risk_code": getattr(exc, "risk_code", None) or "source_required_field_missing",
                "error_field": getattr(exc, "field", None) or "entries", "source": source.text()}


def _review(code: str, source: SourceKey, document_id: str | None = None) -> dict[str, Any]:
    return {"created": 0, "skipped": 1, "status": "review", "error": code, "document_id": document_id,
            "source": source.text()}


async def _apply(db, *, source: SourceKey, payload: dict[str, Any], supplement_of: str | None) -> dict[str, Any]:
    from .erpnext_ledger import Ledger
    from .plan_orders import sync_order_lines, sync_source_plan_order

    if not str(payload.get("order_no") or "").strip():
        # 各渠道订单号的字段名不同（微信读单写 customer_order_no）。
        channel_order_no = str(payload.get("customer_order_no") or "").strip()
        if channel_order_no:
            payload["order_no"] = channel_order_no
    lines = await _normalized_lines(source, payload)
    if problem := _problem(lines):
        return _review(problem, source)
    if lines[0].get("customer_party_id") is None:
        # 原生订单要有客户：客户还没认出来的不记，交值班台认客户。
        return _review("sales_plan_customer_unresolved", source)
    numbered = [line for line in lines if line.get("order_no")]
    ledger = Ledger.open()
    try:
        if supplement_of is not None:
            return await _supplement(ledger, source, numbered, str(supplement_of))
        decision, document_id = "same_source", None
        by_order: dict[str, list[dict[str, Any]]] = {}
        for line in numbered:
            by_order.setdefault(str(line["order_no"]), []).append(line)
        party_id = lines[0]["customer_party_id"]
        for order_no, group in sorted(by_order.items()):
            current = await _current_order_lines(ledger, int(party_id), order_no)
            taken = {_identity_key(item.get("bizhub_customer_order_line"), item.get("bizhub_customer_delivery_batch")): item
                     for item in current}
            rewrite = []
            for line in group:
                item = taken.get(_identity_key(line.get("order_line"), line.get("batch_no")))
                owner = _plan_source_of(item)
                if item is not None and owner and owner != line["line_source"]:
                    return _review("sales_plan_order_batch_taken", source, item.get("parent"))
                if item is not None and Decimal(str(item.get("delivered_qty") or 0)) > 0:
                    # 已经发过货的行由发货单记已发（少发结清、按实发改过的行）：计划再送一遍不重写这一行。
                    continue
                rewrite.append(line)
                if item is None:
                    decision = "new"
                elif decision == "same_source" and not _same_line(item, line):
                    decision = "amend"
            ref = await sync_order_lines(db, ledger, int(party_id), order_no, rewrite) if rewrite else None
            if ref is None and current:
                ref = SimpleNamespace(name=current[0]["parent"])
            document_id = document_id or (ref.name if ref else None)
        unnumbered = [line for line in lines if not line.get("order_no")]
        if unnumbered or not numbered:
            from .plan_orders import source_order_identity

            found = await ledger.current("Sales Order", source_order_identity(source.kind, source.ref))
            if found is None:
                decision = "new"
            elif decision == "same_source":
                doc = await ledger.erp.get("Sales Order", found["name"])
                # 已经发过货的订单由发货单记已发（按块下单的那行已按实发改过）：计划再送一遍算同来源，不重写。
                open_lines = [line for line in unnumbered if not line["closed"]]
                if float(doc.get("per_delivered") or 0) <= 0 and (
                        len(doc["items"]) != len(open_lines)
                        or not all(_same_line(item, line) for item, line in zip(doc["items"], open_lines))):
                    decision = "amend"
            ref = await sync_source_plan_order(db, ledger, source_kind=source.kind, source_ref=source.ref, lines=unnumbered)
            document_id = document_id or (ref.name if ref else None)
    finally:
        await ledger.close()
    created = int(decision == "new")
    return {"created": created, "updated": int(decision == "amend"), "skipped": int(decision == "same_source"),
            "status": "applied", "decision": decision,
            "document_id": document_id, "source": source.text()}


def _plan_source_of(item: Mapping[str, Any] | None) -> str:
    """订单行上记的计划来源（``msg:…``、``mail:…``）；没记的、整库搬迁带的别的键都当来源不明。"""

    key = str((item or {}).get(LINE_FIELD) or "")
    return key if key.partition(":")[0] in PLAN_SOURCE_KINDS else ""


def _same_line(item: Mapping[str, Any], line: Mapping[str, Any]) -> bool:
    return (str(item.get("delivery_date") or "") == str(line.get("business_date") or "")
            and Decimal(str(item.get("qty") or 0)) == Decimal(str(line.get("planned_quantity") or 0))
            and Decimal(str(item.get("rate") or 0)) == Decimal(str(line.get("unit_price") or 0))
            and not line.get("closed"))


async def _supplement(ledger, source: SourceKey, lines: list[dict[str, Any]], order_name: str) -> dict[str, Any]:
    """模型指的那张订单：还开着、订单号对得上、同订单行同批次数量相同，才算它的补充证据（零写入）。"""

    try:
        doc = await ledger.erp.get("Sales Order", order_name)
    except Exception:  # noqa: BLE001 - 订单不在（或读不到）一律当模型指错，转人工
        doc = None
    if doc is None or int(doc.get("docstatus") or 0) != 1 or doc.get("status") == "Closed":
        return _review("sales_plan_supplement_target_missing", source, order_name)
    for line in lines:
        if str(doc.get("po_no") or "") != str(line.get("order_no") or ""):
            return _review("sales_plan_supplement_order_no_mismatch", source, order_name)
        item = next((row for row in doc["items"] if _identity_key(row.get("bizhub_customer_order_line"),
                     row.get("bizhub_customer_delivery_batch")) == _identity_key(line.get("order_line"), line.get("batch_no"))
                     ), None)
        if item is None or Decimal(str(item.get("qty") or 0)) != Decimal(str(line.get("planned_quantity") or 0)):
            return _review("sales_plan_supplement_quantity_mismatch", source, order_name)
    if not lines:
        return _review("sales_plan_supplement_order_no_mismatch", source, order_name)
    return {"created": 0, "skipped": 1, "status": "applied", "decision": "supplement", "document_id": order_name,
            "source": source.text()}


async def _current_order_lines(ledger, party_id: int, order_no: str) -> list[dict[str, Any]]:
    from .plan_orders import order_identity

    found = await ledger.current("Sales Order", order_identity(party_id, order_no))
    if found is None:
        return []
    doc = await ledger.erp.get("Sales Order", found["name"])
    return [{**item, "parent": doc["name"]} for item in doc["items"]]


# ------------------------------------------------------------------ 读计划行（只读 ERPNext）


def _order_source(identity: str) -> tuple[str, str] | None:
    """没写订单号的计划订单：身份就是计划的来源（微信消息认作老消息行，其余是 ``…:sales_plan:src:<来源>``）。"""

    from backend.kernel.runtime.public import legacy_row_ref

    message_prefix = legacy_row_ref("wechat_messages", 0)[:-1]
    if identity.startswith(message_prefix) and identity[len(message_prefix):].isdigit():
        return "msg", identity[len(message_prefix):]
    marker = ":sales_plan:src:"
    if marker in identity:
        kind, _, ref = unquote(identity.split(marker, 1)[1]).partition(":")
        return kind, ref
    return None


async def load_sales_plan_lines(
    db: AsyncSession,
    *,
    party_ids: Iterable[int] | None = None,
    source_kinds: Iterable[str] | None = None,
) -> list[dict[str, Any]]:
    """有效计划（原生销售订单）的当前行：订单号、订单行、批次、计划量、单位、交期、已发、来源，可按客户、来源种类过滤。

    ``document_id`` 是订单号（ERPNext 单号），``line_ref`` 是订单行；关了的订单不算有效计划。"""

    from .erpnext_ledger import Ledger, identity_of
    from .ledger_documents import party_name
    from .plan_orders import ORDER_NAMESPACE

    wanted_parties = None if party_ids is None else sorted({int(value) for value in party_ids})
    names = None
    if wanted_parties is not None:
        names = {await party_name(db, party_id): party_id for party_id in wanted_parties}
        if not names:
            return []
    kinds = None if source_kinds is None else set(source_kinds)
    ledger = Ledger.open()
    child = "`tabSales Order Item`"
    try:
        filters = [["company", "=", ledger.config.company], ["docstatus", "=", 1], ["status", "!=", "Closed"]]
        if names is not None:
            filters.append(["customer", "in", sorted(names)])
        rows = await ledger.erp.list("Sales Order", fields=[
            "name", "customer", "po_no", "status", "transaction_date", "bizhub_source_key", "bizhub_order_sources",
            *(f"{child}.{field} as {field}" for field in (
                "item_code", "item_name", "description", "uom", "qty", "delivered_qty", "delivery_date", "rate",
                "bizhub_customer_order_line", "bizhub_customer_delivery_batch", LINE_FIELD)),
            f"{child}.name as detail_name"], filters=filters, order_by="name asc")
    finally:
        await ledger.close()
    output: list[dict[str, Any]] = []
    for row in rows:
        if not row.get("detail_name"):
            continue
        identity = identity_of(str(row.get("bizhub_source_key") or ""))
        own = _order_source(identity)
        if not identity.startswith(ORDER_NAMESPACE + ":") and own is None:
            continue
        line_key = _plan_source_of(row)
        if line_key:
            kind, _, ref = line_key.partition(":")
        else:
            # 本改动以前建的订单行没记来源明细键：没订单号的按订单身份认来源，按订单号的来源不明（只认订单号）。
            kind, ref = own or ("", "")
        if kinds is not None and kind not in kinds:
            continue
        product, _, spec = str(row.get("description") or "").partition(" · ")
        output.append({
            "document_id": row["name"], "line_ref": row["detail_name"], "order_no": str(row.get("po_no") or "") or None,
            "order_line": str(row.get("bizhub_customer_order_line") or "") or None,
            "batch_no": str(row.get("bizhub_customer_delivery_batch") or "") or None,
            "customer_name": row["customer"],
            "customer_party_id": (names or {}).get(row["customer"]),
            "item_code": row["item_code"], "product_name": row.get("item_name") or product or None,
            "spec_hint": spec.split("；", 1)[0] or None,
            "planned_quantity": str(row["qty"]), "planned_unit": row["uom"],
            "unit_price": row.get("rate"),
            "delivered_quantity": str(row.get("delivered_qty") or 0),
            "business_date": str(row.get("delivery_date") or "") or None,
            "ordered_at": str(row.get("transaction_date") or "") or None,
            "order_status": row.get("status"), "source_kind": kind, "source_ref": ref,
            # 订单上记的下单来源，历史订单靠已登记的邮件来源键关联原邮件。
            "order_sources": [value for value in str(row.get("bizhub_order_sources") or "").splitlines() if value],
        })
    return output


async def sales_plan_documents_by_source(db: AsyncSession, sources: Iterable[SourceKey]) -> dict[SourceKey, str]:
    """来源 → 记着这条计划的有效原生订单号（只读）。"""

    wanted = list(dict.fromkeys(sources))
    if not wanted:
        return {}
    found: dict[SourceKey, str] = {}
    for line in await load_sales_plan_lines(db, source_kinds={source.kind for source in wanted}):
        for source in wanted:
            if line["source_kind"] == source.kind and (
                    line["source_ref"] == source.ref or str(line["source_ref"]).startswith(f"{source.ref}:")):
                found.setdefault(source, line["document_id"])
    return found


async def sales_plan_order_batch_taken(
    db: AsyncSession, *, order_no: str, batch_no: str, order_line: str = "", exclude_source: str | None = None,
) -> str | None:
    """订单号 + 订单行 + 批次号已被另一条来源的计划占着时返回那张订单号（这三项唯一）。"""

    wanted = (str(order_no).strip(), *_identity_key(order_line, batch_no))
    if not wanted[0]:
        return None
    for line in await load_sales_plan_lines(db):
        if exclude_source is not None and f"{line['source_kind']}:{line['source_ref']}" == exclude_source:
            continue
        if (str(line.get("order_no") or "").strip(), *_identity_key(line.get("order_line"), line.get("batch_no"))) == wanted:
            return str(line["document_id"])
    return None


__all__ = [
    "LINE_FIELD",
    "apply_sales_plan",
    "load_sales_plan_lines",
    "sales_plan_documents_by_source",
    "sales_plan_order_batch_taken",
]
