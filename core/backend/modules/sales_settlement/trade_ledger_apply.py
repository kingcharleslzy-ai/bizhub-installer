"""读单客户下单、收款和开票，分别交给销售计划和销售结算的原生单据写口。"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Mapping
from dataclasses import dataclass
from datetime import date as date_type
from decimal import Decimal
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession
from backend.kernel.runtime.public import DocumentKernelError, PAGE_LINES_KEY, SourceKey, finite_decimal

from backend.modules.platform.agent_runtime.public import (
    require_trade_record_module_enabled,
)

from backend.modules.platform.source_ingress.public import SourceMessage
from .policy import settlement_policy
from .sales_payment_service import SalesPaymentError, normalize_sales_payment_reference, sales_payment_write_date
from .sales_settlement_service import SalesSettlementError, resolve_own_company_identity
from backend.modules.platform.operations.public import LedgerError
from backend.modules.platform.agent_runtime.public import (
    _to_int,
    resolve_message_business_date,
)


async def apply_sales_invoice_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "review",
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict:
    """Delegate one generic invoice to its owner and allocate only exact anchors.

    ``dry_run``：预览，同一套编译和核对，只查不写（不开写事务、不建单、不挂接、不向账本发请求）。"""

    require_trade_record_module_enabled("sales_invoice")

    policy = settlement_policy()
    invoice_date = policy.resolve_write_time(
        payload.get("invoice_date") if payload.get("invoice_date") not in (None, "")
        else payload.get("business_date"), semantic="history"
    )[0] or resolve_message_business_date(message)
    if invoice_date is None:
        return {"type": "sales_invoice", "created": 0, "error": "invoice_date_missing"}
    try:
        # 按买方名认出唯一正式客户（企业主数据的认人做法，经策略口交进来）。
        await policy.close_invoice_customer(
            db,
            payload=payload,
            source_scope=str(message.group_name or ""),
        )
        customer_party_id = _to_int(payload.get("customer_party_id"))
        if customer_party_id is None:
            raise SalesSettlementError("customer_party_id_missing")
        evidence_ids: list[int] = []
        for raw_id in [
            int(message.id),
            *(payload.get("source_message_ids") or []),
            *(payload.get("linked_context_message_ids") or []),
        ]:
            value = _to_int(raw_id)
            if value is not None and value not in evidence_ids:
                evidence_ids.append(value)
        return await _apply_sales_invoice_direct(
            db, payload=payload, customer_party_id=customer_party_id, invoice_date=invoice_date,
            evidence_ids=evidence_ids, confirmed_correction=confirmed_correction, dry_run=dry_run)
    except (SalesSettlementError, TypeError, ValueError, LedgerError) as exc:
        # 口子拦下（大白话原因）交模型或值班台；ERPNext 暂时连不上不在这里接，照读单现成的等待重试走，整件不记。
        return {"type": "sales_invoice", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None)}


async def _apply_sales_invoice_direct(
    db, *, payload, customer_party_id, invoice_date, evidence_ids, confirmed_correction, dry_run,
) -> dict:
    """按票号、方向和我方主体归档销项税票及电子原件。"""

    from contextlib import nullcontext
    from decimal import Decimal

    from backend.kernel.runtime.public import preview_only
    from . import sales_money
    from .erpnext_ledger import Ledger
    from .ledger_documents import party_name

    raw_number = str(payload.get("invoice_number") or payload.get("invoice_no") or "").strip()
    if not raw_number:
        raise SalesSettlementError("invoice_number_missing")
    raw_total = next(
        (payload[key] for key in ("total_amount", "tax_inclusive_amount", "amount") if payload.get(key) not in (None, "")),
        0,
    )
    total = Decimal(str(raw_total))
    raw_rate = payload.get("tax_rate")
    # 免税票显式 tax_rate=0 不能被 or 误判成缺失回退默认税率（#4136）。
    rate = raw_rate if raw_rate not in (None, "") else settlement_policy().threshold("default_vat_rate")
    tax = payload.get("tax_amount")
    tax = Decimal(str(tax)) if tax not in (None, "") else (total * Decimal(str(rate)) / (1 + Decimal(str(rate)))).quantize(Decimal("0.01"))
    customer = await party_name(db, customer_party_id)
    original = None
    if total < 0:
        original = sales_money.vat_original_number(payload.get("notes"))
        if not original:
            raise SalesSettlementError("red_invoice_original_unresolved:红字票的原票号没写或不止一张，交值班台认原票")
    with preview_only() if dry_run else nullcontext():
        result = await sales_money.put_vat_invoice(
            invoice_number=raw_number, invoice_date=invoice_date, party=customer,
            issuer_name=payload.get("issuer_legal_name") or payload.get("seller_name") or payload.get("issuer_name") or "",
            issuer_tax_id=payload.get("issuer_tax_id") or payload.get("seller_tax_id") or "",
            buyer_name=str(payload.get("customer_legal_name") or payload.get("buyer_name") or customer),
            buyer_tax_id=str(payload.get("customer_tax_id") or payload.get("buyer_tax_id") or ""),
            net_total=total - tax, tax_amount=tax, grand_total=total, invoice_type=payload.get("invoice_type"),
            basis=payload.get("notes"), return_against=original, face_lines=payload.get("entries"),
            evidence_message_ids=evidence_ids, correction=bool(confirmed_correction), db=db,
        )
    done = result.get("status") == "already_done" or bool(result.get("kept_recorded"))
    return {"type": "sales_invoice", "created": 0 if done else 1, "updated": 0, "invoice_id": None,
            "invoice_ref": result.get("name"), "deduplicated": done,
            "allocation_count": 0, "linked": 0,
            "allocation_status": "unallocated",
            **({"dry_run": True} if dry_run else {}), "summary": result.get("summary")}


def _sales_payment_source(
    message_id: int,
    reference: str,
    payload: Mapping[str, Any],
    *,
    customer_party_id: int,
    amount: Any,
) -> str:
    """构造销售收款来源身份（#4126）：
    - 带流水号：``<消息号>:<流水号>``；
    - 同一条消息拆出多笔（>=2 笔）无流水号收款时，拼入稳定候选槽位或往来方＋金额摘要，防止后一笔按同源键作废覆盖前一笔；
    - 单笔无流水号消息保持原 ``<消息号>``，确保历史重放 100% 幂等且值班台单笔更正（同源作废重开）正常工作。"""
    if reference:
        return f"{int(message_id)}:{reference}"
    explicit_slot = str(payload.get("payment_source_slot") or payload.get("source_slot") or "").strip()
    if explicit_slot:
        return f"{int(message_id)}:{explicit_slot}"
    sibling_count = _to_int(payload.get("same_message_payment_count") or payload.get("sibling_payment_count")) or 0
    if sibling_count >= 2 or bool(payload.get("multi_payment_in_message")):
        slot_payload = {
            "customer_party_id": int(customer_party_id),
            "amount": f"{Decimal(str(amount)):.2f}",
            **({"index": int(idx)} if (idx := _to_int(payload.get("payment_candidate_index"))) is not None else {}),
        }
        digest = hashlib.sha256(
            json.dumps(slot_payload, ensure_ascii=False, sort_keys=True).encode("utf-8")
        ).hexdigest()[:12]
        return f"{int(message_id)}:item:{digest}"
    return str(int(message_id))


@dataclass(frozen=True)
class SalesPaymentInput:
    """Receipt facts after the trade master-data Owner has closed identity."""

    customer_party_id: int
    business_date: date_type
    amount: Any
    payment_method: str
    evidence_message_ids: tuple[int, ...]
    notes: str
    entity: str = ""


async def apply_sales_payment_command(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "review",
    dry_run: bool = False,
    confirmed_correction: bool = False,
) -> dict:
    """Execute a closed receipt through the existing payment Owner, or preview it."""
    require_trade_record_module_enabled("sales_payment")
    try:
        customer_party_id = _to_int(payload.get("customer_party_id"))
        if customer_party_id is None:
            raise SalesPaymentError("customer_party_id_missing")
        value, frozen = settlement_policy().write_date_input(payload, "payment_date", ("business_date",))
        reference = normalize_sales_payment_reference(payload.get("reference_no"))
        business_date = await sales_payment_write_date(db, value,
            source_message_id=message.id,
            customer_party_id=customer_party_id, amount=payload.get("amount"),
            method=str(payload.get("payment_method") or "unknown").strip(), reference=reference, operation_at=frozen)
        payload["payment_date"] = payload["business_date"] = business_date.isoformat()
        evidence_ids = dict.fromkeys(
            value for raw in (
                message.id,
                *(payload.get("source_message_ids") or []),
                *(payload.get("linked_context_message_ids") or []),
            ) if (value := _to_int(raw)) is not None
        )
        raw_entity = str(payload.get("payee_name") or payload.get("entity") or payload.get("payer_entity") or "").strip()
        entity = ""
        if raw_entity:
            try:
                entity, _ = resolve_own_company_identity(raw_entity)
            except SalesSettlementError as exc:
                exc.field = "payee_name"
                raise
        command = SalesPaymentInput(
            customer_party_id=customer_party_id,
            business_date=business_date,
            amount=payload.get("amount"),
            payment_method=str(payload.get("payment_method") or "unknown").strip(),
            evidence_message_ids=tuple(evidence_ids),
            notes=str(payload.get("notes") or ""),
            entity=entity,
        )
        source = _sales_payment_source(
            int(message.id),
            reference,
            payload,
            customer_party_id=customer_party_id,
            amount=command.amount,
        )
        result = await _receive_payment_direct(db, command=command, reference=reference, message=message,
                                               source_kind=source_kind, dry_run=dry_run, source=source,
                                               confirmed_correction=confirmed_correction)
    except (SalesPaymentError, TypeError, ValueError, DocumentKernelError, LedgerError) as exc:
        # 口子拦下（大白话原因）交模型或值班台；ERPNext 暂时连不上不在这里接，照读单现成的等待重试走，整件不记。
        identity = getattr(exc, "occurrence_identity", None)   # 没流水号、像是已记过的同一笔：交值班台判断
        return {"type": "sales_payment", "created": 0, "error": str(exc), "risk_code": getattr(exc, "risk_code", None),
            "error_field":getattr(exc,"field",None),"observed_value":{"occurrence_identity": identity} if identity else getattr(exc,"observed_value",None),
            **({"error_code": "sales_payment_existing_relation_requires_confirmation"} if identity else {})}
    allocated = Decimal(str(result["allocated_amount"]))
    response = {
        "type": "sales_payment",
        "created": int(result.get("created", 1)),
        "updated": int(result.get("updated") or 0),
        "payment_id": int(result["payment_id"]) if result.get("payment_id") is not None else None,
        "payment_ref": result.get("payment_ref"),
        "allocated_amount": f"{allocated:.2f}",
        "allocation_status": "unallocated" if not allocated else
                             "partial" if allocated < Decimal(str(command.amount)) else "allocated",
        "dry_run": dry_run,
    }
    if not response["created"]:
        response.update(deduplicated=bool(result.get("deduplicated")), reason=str(result.get("reason") or "payment_duplicate"))
        if not response["updated"]:
            response["skipped"] = 1
    return response


_INTERNAL_PAYMENT_REF_PREFIXES = ("bizhub:", "bos:", "opening:", "bank_transactions:")


def _has_real_bank_reference(value: Any) -> bool:
    ref = str(value or "").strip()
    return bool(ref) and not ref.startswith(_INTERNAL_PAYMENT_REF_PREFIXES)


async def _receive_payment_direct(
    db, *, command, reference, message, source_kind, dry_run, source=None, confirmed_correction: bool = False,
) -> dict:
    """销售的钱只认 ERPNext（第 6 步）：读单收款直接调销售钱直写口子，本地不存收款决定。来源键沿用原来的收款身份
    （消息号，带票号的“消息:票号”，同消息多笔无号收款带稳定槽位），切换前后同一条消息重交照样认作已记过。没号的转账、承兑读单自己记照旧拦（复核来的放行）。
    ERPNext 暂时连不上照读单现成的等待重试走、整件不记；口子拦下的大白话原因交模型或值班台。"""

    from contextlib import nullcontext

    from backend.kernel.runtime.public import preview_only
    from backend.modules.platform.operations.public import DistinctPaymentRequired, payment_mode_name
    from . import sales_money
    from .erpnext_ledger import Ledger, payment_identity
    from .ledger_documents import party_name

    if command.payment_method in {"bank_acceptance", "bank_transfer"} and not reference and not str(source_kind).startswith("review"):
        raise SalesPaymentError("payment_reference_required_for_auto_apply")
    source = source or (f"{int(message.id)}:{reference}" if reference else str(int(message.id)))
    source_key = payment_identity("msg", source)
    customer = await party_name(db, command.customer_party_id)
    if not reference and command.payment_method in {"", "unknown"} and not confirmed_correction:
        # 暂记收款已按后期银行回单或银行流水补实（写入真实银行流水号或清账日期）后，重放原暂记消息不得回滚银行事实（所有者 12-10 选 A）。
        ledger = Ledger.open()
        try:
            existing_ref = await ledger.current("Payment Entry", source_key)
            existing = await ledger.erp.get("Payment Entry", existing_ref["name"], live=True) if existing_ref else None
        finally:
            await ledger.close()
        if (
            existing
            and str(existing.get("party") or "").strip() == customer
            and Decimal(str(existing.get("paid_amount") or 0)) == Decimal(str(command.amount))
            and (_has_real_bank_reference(existing.get("reference_no")) or bool(existing.get("clearance_date")))
        ):
            return {
                "created": 0,
                "updated": 0,
                "payment_ref": existing["name"],
                "deduplicated": True,
                "reason": "payment_already_bank_verified",
                "allocated_amount": Decimal(str(existing.get("total_allocated_amount") or 0)),
            }
    request = {
        "customer": customer, "posting_date": command.business_date.isoformat(), "amount": str(command.amount),
        "mode_of_payment": payment_mode_name(command.payment_method), "reference_no": reference,
        **({"entity": command.entity} if command.entity else {}),
        "allocations": [], "auto_allocate": True, "source_key": source_key,
        "source_message": source, "basis": command.notes, "evidence_message_ids": list(command.evidence_message_ids),
        "receipt_source_messages": list(command.evidence_message_ids),
        "receipt_window_days": int(settlement_policy().threshold("payment_duplicate_window_days")),
    }
    # 旧扩展包不认识候选核对：第一趟始终只预览，只有负责方认回原单或给出现场版本才能继续。
    with preview_only():
        result = await sales_money.receive_payment(request, db=db)
    for _attempt in range(2):
        if result.get("status") == "already_done":
            break
        if result.get("status") != "receipt_check" or not result.get("receipt_version"):
            raise SalesPaymentError("收款现场核对未返回有效版本，请核对收款入口后重试")
        await DistinctPaymentRequired.check_answer(db, candidates=result["candidate_ids"], party_id=command.customer_party_id,
            amount=command.amount, day=command.business_date, record_type="sales_payment", source_message_id=int(message.id))
        request["receipt_version"] = result["receipt_version"]
        with preview_only() if dry_run else nullcontext():
            result = await sales_money.receive_payment(request, db=db)
        if result.get("status") != "receipt_check":
            break
    if result.get("status") == "receipt_check":
        await DistinctPaymentRequired.check_answer(db, candidates=result["candidate_ids"], party_id=command.customer_party_id,
            amount=command.amount, day=command.business_date, record_type="sales_payment", source_message_id=int(message.id))
        raise SalesPaymentError("核对时收款再次变化，请重新读取原单再办")
    done = result.get("status") == "already_done"
    allocated = result.get("allocated_amount")
    if done and (allocated is None or command.entity):
        # 旧版已办回执不带分配结果，读原单；同时核对收款主体，避免仅改收款主体时被扩展包静默判已记过而仍挂在旧银行户。
        ledger = Ledger.open()
        try:
            old = await ledger.erp.get("Payment Entry", result["name"], live=True)
            if allocated is None:
                allocated = old["total_allocated_amount"]
            old_entity = str(old.get("payer_entity") or "").strip()
            if command.entity and old_entity != command.entity:
                err = SalesPaymentError(
                    f"原收款单 {result['name']} 的收款主体为“{old_entity or '空'}”，与本次指定的“{command.entity}”不同，"
                    "请经通用更正 erpnext.document 同步更正收款主体、银行账户与收款科目"
                )
                err.field = "payee_name"
                err.risk_code = "source_conflict"
                raise err
        finally:
            await ledger.close()
    if allocated is None:
        allocated = sum(Decimal(str(row[2])) for row in result.get("auto_allocated") or ())
    return {"created": 0 if done else 1, "updated": 0, "payment_ref": result.get("name"),
            "deduplicated": done, "reason": "payment_duplicate" if done else "", "allocated_amount": allocated}



async def apply_customer_order_payload(
    *,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool = False,
    dry_run: bool = False,
) -> dict:
    """客户订单（T1 销售计划）正式入口：直接记成原生销售订单（读单写入、人工审核共用）。

    payload 即客户订单消息的解析结果；同源重放零写入，模型判成已有计划的补充证据时只核对不写。``dry_run`` 是读单预览，
    预览、拦下的原因都由通用的计划负责方给（``sales_settlement.apply_sales_plan``）。
    """

    from backend.modules.sales_settlement.public import apply_sales_plan

    require_trade_record_module_enabled("customer_order")
    # 读单模型看过同订单号下已有的计划、判定这条消息就是那张的补充证据时写 sales_plan_document:<ERPNext 销售订单号>。
    linked = re.fullmatch(r"sales_plan_document:(\S+)", str((payload or {}).get("linked_formal_record") or "").strip())
    plan = dict(payload or {})
    entries = plan.get("entries") or []
    lines = []
    for index, entry in enumerate(entries):
        quantity = finite_decimal(entry.get("quantity"))
        unit = entry.get("unit") or entry.get("quantity_unit")
        weight = finite_decimal(entry.get("weight_g"))
        if quantity is None and weight is not None and unit in (None, "g", "克"):
            quantity, unit = weight, "克"
        rate = finite_decimal(entry.get("unit_price"))
        missing = None
        if quantity is None or quantity <= 0:
            missing = ("quantity", "订单行缺少有效的订货数量")
        else:
            rate, missing = settlement_policy().plan_entry_rate(entry, quantity, unit, rate, bool(linked))
        if not missing and not linked and entry.get("commercial_purpose") != "free_sample" and (rate is None or rate <= 0):
            missing = ("unit_price", "订单行缺可用成交单价")
        if missing:
            field, reason = missing
            return {"type": "customer_order", "status": "blocked", "created": 0, "skipped": 1,
                    "document_id": None, "risk_code": "source_required_field_missing",
                    "error_field": f"entries[{index}].{field}", "error": reason}
        lines.append({
            "ordered_quantity_num": quantity, "quantity_unit": unit, "unit_price": rate,
            "product_name": entry.get("product_name") or entry.get("item_name") or plan.get("product_name"),
            "spec_hint": entry.get("spec") or plan.get("spec_hint"),
            "requested_delivery_date": entry.get("requested_delivery_date") or plan.get("requested_delivery_date"),
            "order_line": entry.get("order_line") or (index + 1 if len(entries) > 1 else plan.get("order_line")),
            "batch_no": entry.get("batch_no") or plan.get("batch_no"),
            # 读单选定的 ERPNext 货品编码（#4070）：企业按它核货品，不再按品名、规格文字另认。
            "item_code": entry.get("item_code"),
        })
    if len(lines) == 1:
        plan.update(lines[0])
    elif lines:
        plan[PAGE_LINES_KEY] = lines
    result = await apply_sales_plan(
        db,
        source=SourceKey("msg", str(int(message.id))),
        payload=plan,
        actor=str(source_kind or "trade_ledger_agent"),
        confirmed_correction=bool(confirmed_correction),
        supplement_of=linked.group(1) if linked else None,
        dry_run=dry_run,
    )
    return {
        "type": "customer_order",
        "created": result["created"],
        "updated": result.get("updated", 0),
        "skipped": result["skipped"],
        "status": result["status"],
        **({"duplicate": True} if result.get("decision") in {"same_source", "supplement"} else {}),
        **{key: result[key] for key in ("error", "risk_code", "error_field") if result.get(key)},
        "document_id": result["document_id"],
    }
