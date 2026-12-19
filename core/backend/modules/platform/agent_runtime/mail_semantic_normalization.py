"""Normalize customer order, reconciliation and return mail candidates."""

from __future__ import annotations

from copy import deepcopy
from decimal import Decimal, InvalidOperation
import re
from typing import Any

from backend.kernel.runtime.public import customer_po_number_pattern, find_customer_po_numbers, is_crystal_id
from backend.modules.platform.agent_runtime.public import REVIEW_RISK_DEFINITIONS
from backend.modules.platform.agent_runtime.public import (
    return_reference_tracking_nos,
    sales_tracking_nos,
)
from backend.modules.platform.agent_runtime.public import (
    append_semantic_root_note as _append_semantic_root_note,
    find_semantic_fact as _find_semantic_fact,
    semantic_fact as _semantic_fact,
    set_semantic_number_fact as _set_semantic_number_fact,
    set_semantic_text_fact as _set_semantic_text_fact,
)

def _normalize_mail_return_dispatch_semantics(
    candidate: dict[str, Any],
) -> None:
    """Keep return-list roles distinct from optional fulfillment fields.

    A return table names the supplier/recipient under ``Vendor Name``;
    that label is not evidence for the return dispatch ``customer_name``.  The
    event may also be a request to dispatch, so absence of the optional actual
    dispatch date is information to preserve in notes, not a blocking Review.
    Item quantity/weight uncertainties are deliberately left untouched.
    """

    if str(candidate.get("record_type") or "") != "return_dispatch":
        return
    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    candidate["facts"] = facts
    customer_fact = _find_semantic_fact(facts, "customer_name")
    customer_value = str((customer_fact or {}).get("text_value") or "").strip()
    vendor_texts = [
        " ".join(
            str(evidence.get(key) or "")
            for key in ("raw_text", "visible_text")
        )
        for evidence in candidate.get("evidence") or []
        if isinstance(evidence, dict)
        and "vendor name"
        in " ".join(
            str(evidence.get(key) or "")
            for key in ("raw_text", "visible_text")
        ).casefold()
    ]
    if customer_fact is not None and customer_value and any(
        customer_value.casefold() in text.casefold() for text in vendor_texts
    ):
        facts.remove(customer_fact)
        _append_semantic_root_note(
            candidate,
            f"退货表 Vendor Name：{customer_value}（供应商/收件方，不作为客户）。",
        )

    mislabeled_optional_fields = (
        (
            "shipment_num",
            re.compile(r"vendor\s*code", re.IGNORECASE),
            re.compile(r"(?:shipment\s*num|\bnum\b)", re.IGNORECASE),
            "Vendor code",
            "供应商编码，不作为 SHIPMENT NUM",
        ),
        (
            "packing_slip_no",
            re.compile(r"receipt\s*#", re.IGNORECASE),
            re.compile(r"packing\s*slip", re.IGNORECASE),
            "Receipt#",
            "客户收货凭证号，不作为 Packing Slip",
        ),
    )
    for field, wrong_label, correct_label, display_label, explanation in (
        mislabeled_optional_fields
    ):
        fact = _find_semantic_fact(facts, field)
        value = str((fact or {}).get("text_value") or "").strip()
        if fact is None or not value:
            continue
        field_evidence = [
            " ".join(
                str(evidence.get(key) or "")
                for key in ("raw_text", "visible_text")
            )
            for evidence in candidate.get("evidence") or []
            if isinstance(evidence, dict)
            and str(evidence.get("field") or "") == field
        ]
        if not any(wrong_label.search(text) for text in field_evidence):
            continue
        if any(correct_label.search(text) for text in field_evidence):
            continue
        facts.remove(fact)
        _append_semantic_root_note(
            candidate,
            f"退货表 {display_label}：{value}（{explanation}）。",
        )

    reference_tracking_nos = return_reference_tracking_nos(
        *(
            "\n".join(
                str(evidence.get(key) or "")
                for key in ("raw_text", "visible_text")
            )
            for evidence in candidate.get("evidence") or []
            if isinstance(evidence, dict)
        )
    )
    reference_fact = _find_semantic_fact(facts, "reference_tracking_no")
    if reference_fact is None and len(reference_tracking_nos) == 1:
        _set_semantic_text_fact(
            facts,
            field="reference_tracking_no",
            value=reference_tracking_nos[0],
            semantic_note=(
                "explicitly labelled original Waybill/Airbill; formal "
                "sales-order relation only"
            ),
        )
        reference_fact = _find_semantic_fact(
            facts, "reference_tracking_no"
        )
    dispatch_fact = _find_semantic_fact(facts, "dispatch_status")
    tracking_fact = _find_semantic_fact(facts, "tracking_no")
    dispatch_status = str(
        (dispatch_fact or {}).get("text_value") or ""
    ).strip()
    tracking_values = sales_tracking_nos(
        (tracking_fact or {}).get("text_value")
    )
    if (
        dispatch_status != "confirmed"
        and tracking_fact is not None
        and len(reference_tracking_nos) == 1
        and tracking_values == reference_tracking_nos
    ):
        facts.remove(tracking_fact)
        _append_semantic_root_note(
            candidate,
            "原发货 Waybill/Airbill 仅用于闭合销售单；未登记为本次退货运单。",
        )
    candidate["facts"] = facts

    retained: list[dict[str, Any]] = []
    for uncertainty in candidate.get("uncertainties") or []:
        if not isinstance(uncertainty, dict):
            continue
        field = str(uncertainty.get("field") or "")
        kind = str(uncertainty.get("kind") or "")
        vendor_customer_ambiguity = (
            field == "customer_name"
            and kind == "relation_ambiguous"
            and bool(vendor_texts)
        )
        optional_dispatch_date_absent = (
            field == "dispatch_date" and kind == "missing_source"
        )
        requested_tracking_absent = (
            field == "tracking_no"
            and kind == "missing_source"
            and dispatch_status == "requested"
        )
        if not (
            vendor_customer_ambiguity
            or optional_dispatch_date_absent
            or requested_tracking_absent
        ):
            retained.append(deepcopy(uncertainty))
            continue
        detail = str(uncertainty.get("detail") or "").strip()
        if detail:
            _append_semantic_root_note(candidate, detail)
        if vendor_customer_ambiguity:
            _append_semantic_root_note(
                candidate,
                "退货表 Vendor Name 是供应商/收件方，不作为 customer_name。",
            )
        elif optional_dispatch_date_absent:
            _append_semantic_root_note(
                candidate,
                "来源没有实际发运日期；请求日期、收件日期和原收货日期均不替代 dispatch_date。",
            )
        else:
            _append_semantic_root_note(
                candidate,
                "当前仅为退货寄出请求，来源没有本次退货运单号；待实际寄出证据另行补充。",
            )
    candidate["uncertainties"] = retained

def _append_mail_return_correction_item_note(
    item: dict[str, Any],
    note: str,
) -> None:
    facts = [fact for fact in item.get("facts") or [] if isinstance(fact, dict)]
    notes_fact = _find_semantic_fact(facts, "notes")
    current = str((notes_fact or {}).get("text_value") or "").strip()
    value = "；".join(dict.fromkeys(part for part in (current, note) if part))
    _set_semantic_text_fact(
        facts,
        field="notes",
        value=value,
        semantic_note="preserved physical return-correction observation",
    )
    item["facts"] = facts

def _normalize_mail_return_case_correction_semantics(
    candidate: dict[str, Any],
) -> None:
    """Separate claimed-weight corrections from physical attachment facts.

    The current email is the authority for a claimed-value correction.  A
    readable package or scale photo remains useful physical evidence, but it
    cannot contradict that different fact class.  This normalization is
    deliberately confined to ``return_case_correction`` and never invents a
    value or relation.
    """

    if str(candidate.get("record_type") or "") != "return_case_correction":
        return

    items_by_ref = {
        str(item.get("item_ref") or ""): item
        for item in candidate.get("items") or []
        if isinstance(item, dict) and str(item.get("item_ref") or "")
    }
    invalid_identifier_refs: set[str] = set()
    for item_ref, item in items_by_ref.items():
        facts = [
            fact for fact in item.get("facts") or [] if isinstance(fact, dict)
        ]
        crystal_fact = _find_semantic_fact(facts, "crystal_id")
        crystal_id = str((crystal_fact or {}).get("text_value") or "").strip()
        if not crystal_id or is_crystal_id(crystal_id, suffix=True):
            continue
        invalid_identifier_refs.add(item_ref)
        _append_mail_return_correction_item_note(
            item,
            f"来源标签 {crystal_id} 不是 K/L 正式晶体编号，仅作为客户外部号查询正式原发货。",
        )

    readable_email_scopes: dict[str, int] = {}
    physical_image_scopes: set[str] = set()
    any_physical_image = False
    for evidence in candidate.get("evidence") or []:
        if not isinstance(evidence, dict):
            continue
        field = str(evidence.get("field") or "")
        item_ref = str(evidence.get("item_ref") or "")
        medium = str(evidence.get("medium") or "")
        readable = str(evidence.get("readability") or "") == "readable"
        if (
            field == "corrected_claimed_weight_g"
            and medium == "email"
            and readable
        ):
            readable_email_scopes[item_ref] = (
                readable_email_scopes.get(item_ref, 0) + 1
            )
        if field == "crystal_id" and item_ref in invalid_identifier_refs:
            evidence["field"] = "notes"
            continue
        if field != "corrected_claimed_weight_g" or medium != "image":
            continue
        physical_image_scopes.add(item_ref)
        any_physical_image = True
        visible = str(
            evidence.get("visible_text") or evidence.get("raw_text") or ""
        ).strip()
        note = (
            f"附件实物标签可见重量 {visible}，作为实物观察保留，不作为客户申报纠错值。"
            if visible
            else "附件重量作为实物观察保留，不作为客户申报纠错值。"
        )
        if item_ref and item_ref in items_by_ref:
            _append_mail_return_correction_item_note(items_by_ref[item_ref], note)
        else:
            _append_semantic_root_note(candidate, note)
            evidence["item_ref"] = None
        evidence["field"] = "notes"

    retained: list[dict[str, Any]] = []
    for uncertainty in candidate.get("uncertainties") or []:
        if not isinstance(uncertainty, dict):
            continue
        item_ref = str(uncertainty.get("item_ref") or "")
        claimed_physical_classification = (
            uncertainty.get("kind") == "source_conflict"
            and uncertainty.get("field") == "corrected_claimed_weight_g"
            and readable_email_scopes.get(item_ref, 0) == 1
            and (
                item_ref in physical_image_scopes
                if item_ref
                else any_physical_image
            )
        )
        if not claimed_physical_classification:
            retained.append(deepcopy(uncertainty))
            continue
        detail = str(uncertainty.get("detail") or "").strip()
        if detail:
            _append_semantic_root_note(
                candidate,
                f"申报纠错值与附件实物观察分属不同事实：{detail}",
            )
    candidate["uncertainties"] = retained

def _normalize_mail_candidate_value_shapes(
    candidate: dict[str, Any], *, tax_tolerance,
) -> None:
    """Canonicalize harmless model value-shape drift before strict validation.

    Mail evidence is allowed to describe the same business value with a
    numeric line identifier or a natural-language enum label.  Those output
    shape differences must not erase otherwise readable PO/return facts.  We
    only canonicalize fields whose business meaning is already explicit,
    preserve the model's original wording in notes, and use ``unknown`` when
    the wording cannot be mapped safely.  Completeness and Owner gates still
    decide whether the resulting business candidate may be applied.
    """

    record_type = str(candidate.get("record_type") or "")
    if record_type not in {
        "po_order",
        "invoice",
        "quality_reject",
        "return_dispatch",
    }:
        return

    if record_type in {"po_order", "invoice"}:
        for item in candidate.get("items") or []:
            if not isinstance(item, dict):
                continue
            facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            if record_type == "po_order":
                for field in ("line_no", "shipment_num", "part_number"):
                    fact = _find_semantic_fact(facts, field)
                    if fact is None or fact.get("value_kind") not in {
                        "number",
                        "integer",
                    }:
                        continue
                    raw_value = (
                        fact.get("number_value")
                        if fact.get("value_kind") == "number"
                        else fact.get("integer_value")
                    )
                    if raw_value is None:
                        continue
                    if isinstance(raw_value, float) and raw_value.is_integer():
                        raw_value = int(raw_value)
                    _set_semantic_text_fact(
                        facts,
                        field=field,
                        value=str(raw_value),
                        semantic_note="numeric mail identifier canonicalized as text",
                    )
            item["facts"] = facts

    facts = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    if record_type == "invoice":
        total_amount = _semantic_fact_scalar(facts, "total_amount")
        tax_amount = _semantic_fact_scalar(facts, "tax_amount")
        line_facts = [
            [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            for item in candidate.get("items") or []
            if isinstance(item, dict)
        ]
        line_amounts = [
            _semantic_fact_scalar(item_facts, "line_amount")
            for item_facts in line_facts
        ]
        line_tax_amounts = [
            _semantic_fact_scalar(item_facts, "tax_amount")
            for item_facts in line_facts
        ]
        if (
            total_amount not in (None, "")
            and tax_amount not in (None, "")
            and line_amounts
            and all(value not in (None, "") for value in line_amounts)
            and len(line_tax_amounts) == len(line_amounts)
            and all(value not in (None, "") for value in line_tax_amounts)
        ):
            try:
                observed_total = Decimal(str(total_amount))
                observed_tax = Decimal(str(tax_amount))
                line_total = sum(
                    (Decimal(str(value)) for value in line_amounts),
                    Decimal("0"),
                )
                line_tax_total = sum(
                    (Decimal(str(value)) for value in line_tax_amounts),
                    Decimal("0"),
                )
            except (InvalidOperation, TypeError, ValueError):
                pass
            else:
                if (
                    observed_tax > 0
                    and abs(line_total - observed_total)
                    <= tax_tolerance()
                    and abs(line_tax_total - observed_tax)
                    <= tax_tolerance()
                ):
                    inclusive_total = observed_total + observed_tax
                    _set_semantic_number_fact(
                        facts,
                        field="total_amount",
                        value=float(inclusive_total),
                        semantic_note=(
                            "server canonicalized visible pre-tax line total "
                            "plus closed line tax as invoice inclusive total"
                        ),
                    )
                    candidate["facts"] = facts
                    _append_semantic_root_note(
                        candidate,
                        "模型 total_amount 对应未税合计；服务端按逐行未税金额与逐行税额精确闭合为价税合计。",
                    )
                    facts = [
                        fact
                        for fact in candidate.get("facts") or []
                        if isinstance(fact, dict)
                    ]
    for field in ("po_number", "shipment_num", "packing_slip_no"):
        fact = _find_semantic_fact(facts, field)
        if fact is None or fact.get("value_kind") not in {
            "number",
            "integer",
        }:
            continue
        raw_value = (
            fact.get("number_value")
            if fact.get("value_kind") == "number"
            else fact.get("integer_value")
        )
        if raw_value is None:
            continue
        if isinstance(raw_value, float) and raw_value.is_integer():
            raw_value = int(raw_value)
        _set_semantic_text_fact(
            facts,
            field=field,
            value=str(raw_value),
            semantic_note="numeric mail identifier canonicalized as text",
        )
    if record_type == "quality_reject":
        reason = _find_semantic_fact(facts, "reason")
        if reason is None or reason.get("value_kind") == "null":
            observed_reason = next(
                (
                    str(
                        evidence.get("visible_text")
                        or evidence.get("raw_text")
                        or ""
                    ).strip()
                    for evidence in candidate.get("evidence") or []
                    if isinstance(evidence, dict)
                    and not str(evidence.get("item_ref") or "").strip()
                    and evidence.get("field")
                    in {
                        "reason",
                        "rejected_quantity",
                        "rejected_weight_g",
                        "deduction_percentage",
                    }
                    and evidence.get("readability") == "readable"
                    and re.search(
                        r"[\u4e00-\u9fff]{2}|[A-Za-z]{4,}",
                        str(
                            evidence.get("visible_text")
                            or evidence.get("raw_text")
                            or ""
                        ),
                    )
                ),
                "",
            )
            if observed_reason:
                _set_semantic_text_fact(
                    facts,
                    field="reason",
                    value=observed_reason,
                    semantic_note=(
                        "quality reason preserved from directly readable "
                        "rejection evidence"
                    ),
                )
        disposition = _find_semantic_fact(facts, "return_disposition")
        original = str((disposition or {}).get("text_value") or "").strip()
        if original and original not in {
            "physical_return",
            "financial_only",
            "mixed",
            "unknown",
        }:
            physical = any(
                phrase in original
                for phrase in ("退货", "退回", "寄回", "实物退")
            ) and not any(
                phrase in original
                for phrase in ("不退实物", "无需退回", "不用退回")
            )
            financial = any(
                phrase in original
                for phrase in ("只扣款", "仅扣款", "只扣减", "仅扣减", "不退实物")
            )
            normalized = (
                "mixed"
                if physical and financial
                else "physical_return"
                if physical
                else "financial_only"
                if financial
                else "unknown"
            )
            _set_semantic_text_fact(
                facts,
                field="return_disposition",
                value=normalized,
                semantic_note=f"original return disposition wording: {original}",
            )
            candidate["facts"] = facts
            _append_semantic_root_note(candidate, f"客户退货处理原话：{original}")
            facts = [
                fact
                for fact in candidate.get("facts") or []
                if isinstance(fact, dict)
            ]
    elif record_type == "return_dispatch":
        candidate["facts"] = facts
        for item in candidate.get("items") or []:
            if not isinstance(item, dict):
                continue
            item_facts = [
                fact
                for fact in item.get("facts") or []
                if isinstance(fact, dict)
            ]
            line_no = _find_semantic_fact(item_facts, "line_no")
            if line_no is not None:
                line_value = next(
                    (
                        line_no.get(key)
                        for key in (
                            "text_value",
                            "integer_value",
                            "number_value",
                        )
                        if line_no.get(key) not in (None, "")
                    ),
                    None,
                )
                item_facts.remove(line_no)
                if line_value is not None:
                    _append_semantic_root_note(
                        candidate,
                        f"退货表行号：{line_value}",
                    )
            item["facts"] = item_facts


        dispatch = _find_semantic_fact(facts, "dispatch_status")
        original = str((dispatch or {}).get("text_value") or "").strip()
        if original and original not in {"requested", "confirmed", "unknown"}:
            confirmed = any(
                phrase in original
                for phrase in ("已寄出", "已发出", "已发运", "已交寄")
            )
            requested = any(
                phrase in original
                for phrase in ("请寄出", "安排寄出", "待寄出", "请求寄出")
            )
            normalized = (
                "confirmed"
                if confirmed
                else "requested"
                if requested
                else "unknown"
            )
            _set_semantic_text_fact(
                facts,
                field="dispatch_status",
                value=normalized,
                semantic_note=f"original dispatch status wording: {original}",
            )
            candidate["facts"] = facts
            _append_semantic_root_note(candidate, f"退货物流状态原话：{original}")
            facts = [
                fact
                for fact in candidate.get("facts") or []
                if isinstance(fact, dict)
            ]
    candidate["facts"] = facts

def _normalize_outgoing_mail_thread_context(
    candidate: dict[str, Any],
    *,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Do not re-book quoted/requested events from our outgoing reply.

    Mail direction is deterministic envelope metadata, not a model guess.  An
    outgoing reply may quote the customer's entire rejection thread, so a
    model can correctly read those words while assigning them to either a new
    rejection or a new requested return.  A return with an actual tracking
    number or explicit confirmed dispatch remains a formal event, as do
    current formal outgoing attachments such as invoices.
    """

    record_type = str(candidate.get("record_type") or "")
    if record_type not in {
        "po_order",
        "customer_statement",
        "quality_reject",
        "return_dispatch",
    }:
        return
    source_refs = [
        str(item).strip()
        for item in candidate.get("source_refs") or []
        if str(item).strip()
    ]
    if not source_refs or any(
        str((source_catalog.get(source_ref) or {}).get("mail_direction") or "")
        != "outgoing_self"
        for source_ref in source_refs
    ):
        return

    facts_before = [
        fact
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict)
    ]
    if record_type == "return_dispatch":
        tracking = _find_semantic_fact(facts_before, "tracking_no") or {}
        tracking_text = str(tracking.get("text_value") or "").strip()
        dispatch = _find_semantic_fact(facts_before, "dispatch_status") or {}
        dispatch_text = str(dispatch.get("text_value") or "").strip()
        confirmed_dispatch = dispatch_text == "confirmed"
        if tracking_text or confirmed_dispatch:
            return

    original_purpose = str(candidate.get("business_purpose") or "").strip()
    summary_by_record_type = {
        "po_order": (
            "我方发送或回复的 PO 资料只作接单和沟通凭证，不形成新的客户 PO。"
        ),
        "customer_statement": (
            "我方发送或回复的对账资料只作沟通凭证，不形成新的客户对账口径。"
        ),
        "quality_reject": (
            "我方回复当前邮件线程；引用的客户质量拒收内容只作为上下文，"
            "不形成新的质量拒收。"
        ),
        "return_dispatch": (
            "我方回复当前邮件线程；引用的待退货内容只作为上下文，"
            "没有实际寄出证据时不形成新的退货寄出。"
        ),
    }
    retained_fields = {
        "message_date",
        "subject",
        "sender",
        "attachment_refs",
        "notes",
    }
    facts = [
        deepcopy(fact)
        for fact in candidate.get("facts") or []
        if isinstance(fact, dict) and fact.get("field") in retained_fields
    ]
    facts.append(
        _semantic_fact(
            "summary",
            value_kind="text",
            value=summary_by_record_type[record_type],
            semantic_note="server-owned outgoing mail direction policy",
        )
    )
    facts.append(
        _semantic_fact(
            "requires_reply",
            value_kind="boolean",
            value=False,
            semantic_note="current message is our outgoing reply",
        )
    )
    candidate.update(
        {
            "record_type": "business_note",
            "business_purpose": "我方邮件回复上下文",
            "facts": facts,
            "items": [],
            "evidence": [
                deepcopy(evidence)
                for evidence in candidate.get("evidence") or []
                if isinstance(evidence, dict)
                and not str(evidence.get("item_ref") or "").strip()
                and evidence.get("field")
                in retained_fields | {"business_purpose"}
            ],
            "context_trace_refs": [],
            "uncertainties": [],
        }
    )
    if original_purpose:
        _append_semantic_root_note(
            candidate,
            f"线程引用内容（仅上下文）：{original_purpose}",
        )
    _append_semantic_root_note(
        candidate,
        "当前来源为我方发件；引用的拒收或待退货事实不得再次入账；除正式发票或"
        "已确认退货寄出外，随附历史材料也不得登记为新的 PO 或客户对账事实。",
    )

def _semantic_fact_scalar(facts: list[dict[str, Any]], field: str) -> Any:
    fact = _find_semantic_fact(facts, field)
    if fact is None:
        return None
    for key in (
        "text_value",
        "number_value",
        "integer_value",
        "boolean_value",
    ):
        value = fact.get(key)
        if value not in (None, ""):
            return value
    return None

def _mail_po_items_are_complete(candidate: dict[str, Any]) -> bool:
    items = [
        item
        for item in candidate.get("items") or []
        if isinstance(item, dict)
    ]
    if not items:
        return False
    for item in items:
        facts = [
            fact
            for fact in item.get("facts") or []
            if isinstance(fact, dict)
        ]
        if not all(
            _semantic_fact_scalar(facts, field) not in (None, "")
            for field in ("item_name", "unit", "requested_delivery_date")
        ):
            return False
        if all(
            _semantic_fact_scalar(facts, field) in (None, "")
            for field in ("quantity", "weight_g")
        ):
            return False
    return True

def _enrich_mail_po_candidates_from_source_documents(
    semantic_payload: dict[str, Any],
    *,
    parse_po, unit_code, parsed_note: str, completion_note: str,
    source_catalog: dict[str, dict[str, Any]],
) -> None:
    """Fill fixed-format PO lines after the model has selected PO semantics.

    This is not a keyword classifier.  It only runs for an existing
    ``po_order`` semantic candidate, and only when the candidate's line facts
    are incomplete.  The exact source text is already part of the immutable
    SourceManifest and Owner evidence hash.
    """

    for candidate in semantic_payload.get("candidates") or []:
        if (
            not isinstance(candidate, dict)
            or candidate.get("record_type") != "po_order"
            or _mail_po_items_are_complete(candidate)
        ):
            continue
        rows: list[dict[str, Any]] = []
        for source_ref in candidate.get("source_refs") or []:
            source = source_catalog.get(str(source_ref)) or {}
            content = str(source.get("content") or "")
            if not content:
                continue
            rows.extend(
                parse_po(
                    content,
                    source_file=str(source_ref),
                    order_received_at="",
                    order_from_email="",
                    order_subject="",
                    evidence_id=str(source_ref),
                )
            )
        po_numbers = sorted(
            {
                str(row.get("po_number") or "").strip()
                for row in rows
                if str(row.get("po_number") or "").strip()
            }
        )
        if len(po_numbers) != 1 or not rows:
            continue
        root_facts = [
            fact
            for fact in candidate.get("facts") or []
            if isinstance(fact, dict)
        ]
        existing_po = str(
            _semantic_fact_scalar(root_facts, "po_number") or ""
        ).strip()
        existing_po_numbers = find_customer_po_numbers(existing_po)
        existing_canonical = (
            existing_po_numbers[0]
            if len(existing_po_numbers) == 1
            else existing_po
        )
        if existing_po and existing_canonical != po_numbers[0]:
            candidate.setdefault("uncertainties", []).append(
                {
                    "field": "po_number",
                    "item_ref": None,
                    "kind": "source_conflict",
                    "detail": (
                        f"模型订单号 {existing_po} 与固定格式 PDF "
                        f"订单号 {po_numbers[0]} 不一致。"
                    ),
                    "source_refs": [
                        str(value)
                        for value in candidate.get("source_refs") or []
                        if str(value)
                    ],
                }
            )
            continue
        _set_semantic_text_fact(
            root_facts,
            field="po_number",
            value=po_numbers[0],
            semantic_note=parsed_note,
        )
        requested_dates = sorted(
            {
                str(row.get("requested_delivery_date") or "").strip()
                for row in rows
                if str(row.get("requested_delivery_date") or "").strip()
            }
        )
        if len(requested_dates) == 1:
            _set_semantic_text_fact(
                root_facts,
                field="requested_delivery_date",
                value=requested_dates[0],
                semantic_note="unique delivery date parsed from PO PDF lines",
            )
        candidate["facts"] = root_facts
        parsed_items: list[dict[str, Any]] = []
        for index, row in enumerate(rows, start=1):
            item_facts: list[dict[str, Any]] = []
            text_fields = {
                "line_no": row.get("line_no"),
                "shipment_num": row.get("shipment_num"),
                "part_number": row.get("part_number"),
                "item_name": row.get("product"),
                "spec": row.get("description"),
                # 缺省单位不再写死 "g"：经单位词表把口语音译成正式 unit_code，
                # 词表认不出时留空（宁缺勿错），与 G12 单位口径一致。
                "unit": row.get("unit") or unit_code("g"),
                "requested_delivery_date": row.get(
                    "requested_delivery_date"
                ),
                "notes": row.get("fulfillment_note"),
            }
            for field, value in text_fields.items():
                text_value = str(value or "").strip()
                if text_value:
                    item_facts.append(
                        _semantic_fact(
                            field,
                            value_kind="text",
                            value=text_value,
                            semantic_note=(
                                parsed_note
                            ),
                        )
                    )
            for field, value in (
                ("quantity", row.get("scheduled_qty_g")),
                ("weight_g", row.get("scheduled_qty_g")),
                ("unit_price", row.get("unit_price")),
                ("line_amount", row.get("line_amount")),
            ):
                if value not in (None, ""):
                    item_facts.append(
                        _semantic_fact(
                            field,
                            value_kind="number",
                            value=float(value),
                            semantic_note=(
                                parsed_note
                            ),
                        )
                    )
            parsed_items.append(
                {
                    "item_ref": f"po-pdf-line-{index}",
                    "collection": "items",
                    "facts": item_facts,
                }
            )
        candidate["items"] = parsed_items
        candidate["evidence"] = [
            evidence
            for evidence in candidate.get("evidence") or []
            if isinstance(evidence, dict)
            and not str(evidence.get("item_ref") or "").strip()
        ]
        supplied_fields = {
            "po_number",
            "items",
            "line_no",
            "shipment_num",
            "part_number",
            "item_name",
            "spec",
            "quantity",
            "weight_g",
            "unit",
            "requested_delivery_date",
            "unit_price",
            "line_amount",
        }
        candidate["uncertainties"] = [
            uncertainty
            for uncertainty in candidate.get("uncertainties") or []
            if isinstance(uncertainty, dict)
            and not (
                uncertainty.get("kind") == "missing_source"
                and str(uncertainty.get("field") or "").rsplit(".", 1)[-1]
                in supplied_fields
            )
            and not str(uncertainty.get("item_ref") or "").strip()
        ]
        _append_semantic_root_note(
            candidate,
            completion_note,
        )

def _normalize_mail_context_uncertainties(candidate: dict[str, Any]) -> None:
    """Preserve non-formal mail uncertainty as context instead of Review.

    ``business_note``/``customer_statement``/``unknown`` are deliberately
    context-only and cannot write a business event.  Missing spreadsheet
    headers or unavailable quoted attachments therefore belong in the note,
    not in a business Review or a strict fact-field validation failure.
    """

    if str(candidate.get("record_type") or "") not in {
        "business_note",
        "customer_statement",
        "unknown",
    }:
        return
    for uncertainty in candidate.get("uncertainties") or []:
        if not isinstance(uncertainty, dict):
            continue
        field = str(uncertainty.get("field") or "").strip()
        detail = str(uncertainty.get("detail") or "").strip()
        if field or detail:
            _append_semantic_root_note(
                candidate,
                "上下文未闭合"
                + (f"（{field}）" if field else "")
                + (f"：{detail}" if detail else "。"),
            )
    candidate["uncertainties"] = []

# 邮件物流语境识别：PO 号改走 grammar（customer_po_number_pattern），
# 计量单位改走单位词表的重量/数量维度别名；词表摘要变化时进程内重建。
_MAIL_UNIT_DIMENSIONS = ("weight", "count")
_mail_material_context_cache: tuple[str, "re.Pattern[str]"] | None = None


def _mail_material_context_re(current_measurement_unit_vocabulary) -> "re.Pattern[str]":
    global _mail_material_context_cache
    vocabulary = current_measurement_unit_vocabulary()
    if (
        _mail_material_context_cache is None
        or _mail_material_context_cache[0] != vocabulary.digest
    ):
        unit_tokens = sorted(
            {
                alias
                for alias in vocabulary.aliases
                if vocabulary.dimension_for(alias) in _MAIL_UNIT_DIMENSIONS
            },
            key=len,
            reverse=True,
        )
        units_re = "|".join(re.escape(token) for token in unit_tokens)
        _mail_material_context_cache = (
            vocabulary.digest,
            re.compile(
                rf"(?:\bPO\s*[-:#：]?\s*{customer_po_number_pattern()}\b"
                r"|\bNUM\s*[-:#：]?\s*\d+\b"
                rf"|\d+(?:\.\d+)?\s*(?:{units_re})\b"
                r"|已(?:收到|称重|退回|寄出|发出|签收)|运单|物流|退货|扣重|实收)",
                re.IGNORECASE,
            ),
        )
    return _mail_material_context_cache[1]

_MAIL_RETURN_CONTEXT_RE = re.compile(
    r"(?:退货|退回|拒收|扣重|实收|无实物退货|无实物退回)",
    re.IGNORECASE,
)

def _mail_material_context_risks(
    *,
    agent_name: str,
    record_type: str,
    source_refs: tuple[str, ...],
    source_catalog: dict[str, dict[str, Any]],
    formal_context: list[dict[str, Any]],
    mail_role: str, current_measurement_unit_vocabulary,
) -> list[dict[str, Any]]:
    if agent_name != mail_role or record_type != "business_note":
        return []
    if source_refs and all(
        str((source_catalog.get(source_ref) or {}).get("mail_direction") or "")
        == "outgoing_self"
        for source_ref in source_refs
    ):
        # Our PO/status replies remain visible communication context.  They may
        # still attach to an already-closed return case when deterministic
        # context supplies one, but a missing relation is not a business Review.
        return []
    source_text = "\n".join(
        str((source_catalog.get(source_ref) or {}).get("current_content") or
            (source_catalog.get(source_ref) or {}).get("content") or "")
        for source_ref in source_refs
    )
    if _mail_material_context_re(current_measurement_unit_vocabulary).search(source_text) is None:
        return []
    if _MAIL_RETURN_CONTEXT_RE.search(source_text) is None:
        # PO schedule, shipment-status and acceleration conversations are not
        # return evidence merely because they contain identifiers or weights.
        return []
    case_rows: dict[str, dict[str, Any]] = {}
    order_rows: dict[str, dict[str, Any]] = {}
    for trace in formal_context:
        if not isinstance(trace, dict):
            continue
        trace_relation_type = str(trace.get("relation_type") or "")
        relation_groups: list[tuple[str, list[Any]]] = []
        if trace_relation_type in {"sales_return_case", "sales_order"}:
            relation_groups.append(
                (trace_relation_type, list(trace.get("rows") or []))
            )
        else:
            # Read historical persisted bundles that wrapped candidates under
            # each row while all new tool results use relation_type at trace
            # level and direct candidate rows.
            for relation in trace.get("rows") or []:
                if not isinstance(relation, dict):
                    continue
                relation_groups.append(
                    (
                        str(relation.get("relation_type") or ""),
                        list(relation.get("candidates") or []),
                    )
                )
        for relation_type, candidates in relation_groups:
            for row in candidates:
                if not isinstance(row, dict):
                    continue
                if relation_type == "sales_return_case":
                    identity = str(row.get("sales_return_case_id") or "")
                    if identity:
                        case_rows[identity] = row
                elif relation_type == "sales_order":
                    identity = str(row.get("sales_order_id") or row.get("id") or "")
                    if identity:
                        order_rows[identity] = row
    if len(case_rows) == 1 or (not case_rows and len(order_rows) == 1):
        return []
    definition = REVIEW_RISK_DEFINITIONS["formal_relation_ambiguous"]
    return [
        {
            "code": "formal_relation_ambiguous",
            "field": "formal_case_or_order",
            "source_refs": list(source_refs),
            "observed_value": "邮件包含重量、数量、状态、PO/NUM 或物流增量",
            "formal_context_summary": {
                "return_case_candidate_count": len(case_rows),
                "sales_order_candidate_count": len(order_rows),
                "relation_type": "sales_order_or_return_case",
            },
            "message_zh": "这封邮件包含业务增量，但尚未唯一关联正式退货 Case 或订单。",
            "human_action_zh": "请选择本邮件对应的退货 Case 或订单；确认后系统只补来源关系。",
        }
    ]
