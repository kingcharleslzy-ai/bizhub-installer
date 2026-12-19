"""Fail-open message presentation over fail-closed business writers."""

from __future__ import annotations

import hashlib
import json
from typing import Any

from backend.kernel.runtime.public import find_customer_po_numbers, find_waybills
from backend.modules.platform.source_ingress.public import (
    FAILURE_AGENT_STATUSES,
    PRESENTATION_SCHEMA_VERSION,
    _clean_text,
    _compact_template,
    _dedupe_labels,
    _field,
    _first_display_text,
    _first_items,
    _first_text,
    _first_value,
    _is_display_value,
    _json_list,
    _number_text,
    _other_template,
    _pending_business_review_reason_zh,
    _presentation_sources,
    mail_links_for,
    _sanitize_persisted_display,
    _split_display_fields,
    _technical_payload,
    _template_field_value,
    _unique_item_value,
    _visible_columns,
    mail_display_body_text,
    normalize_mail_display_text,
    persisted_presentation_payload as read_persisted_presentation_payload,
    MailRecord,
)
from backend.modules.platform.source_ingress.public import MessagePresentation


CATEGORY_LABELS = {
    "return": "退货/扣减",
    "po_order": "计划订单",
    "customer_statement": "对账单",
    "invoice": "我方发票及明细",
    "other": "其他",
}
CLASSIFICATION_CATEGORIES = {
    "quality_reject": "return",
    "return_dispatch": "return",
    "po_order": "po_order",
    "customer_statement": "customer_statement",
    "invoice": "invoice",
}
RETURN_DISPLAY_TERM_REPLACEMENTS = (
    ("Vendor Name:", "原表供应商/收件方："),
    ("Vendor Name：", "原表供应商/收件方："),
    ("Orig Date Received", "原收货日期"),
    ("dispatch_date", "实际寄出日期"),
    ("tracking_no", "运单号"),
    ("waybill_no", "运单号"),
    ("dispatch_status", "寄出状态"),
    ("physical_return_required", "是否退回实物"),
)


def _source_waybill_mentions(message: MailRecord) -> list[str]:
    """Return strong identifiers mentioned in source text without assigning meaning."""

    text = mail_display_body_text(message)
    return find_waybills(text)


def _return_business_note(value: Any) -> str:
    text = normalize_mail_display_text(str(value or ""))
    for source, target in RETURN_DISPLAY_TERM_REPLACEMENTS:
        text = text.replace(source, target)
    return _clean_text(text, limit=1200)


def _physical_return_mode_label(value: Any) -> str:
    text = _clean_text(value)
    return {
        "required": "需退实物",
        "not_required": "不退实物",
        "mixed": "部分退回",
        "unknown": "待核对",
        "physical_return": "需退实物",
        "financial_only": "不退实物",
    }.get(text, text)


def _po_items(sources: list[dict[str, Any]]) -> list[dict[str, Any]]:
    raw_items = _first_items(sources)
    if raw_items:
        return [
            {
                **item,
                "item_name": (
                    item.get("item_name")
                    or item.get("product_name")
                    or item.get("product")
                    or item.get("description")
                ),
                "spec": item.get("spec") or item.get("description"),
                "quantity": item.get("quantity", item.get("quantity_g")),
                "unit": (
                    item.get("unit")
                    or ("g" if item.get("quantity_g") not in (None, "") else None)
                ),
                "requested_delivery_date": (
                    item.get("requested_delivery_date")
                    or item.get("delivery_date")
                ),
                "unit_price": (
                    item.get("unit_price")
                    or item.get("unit_price_cny_per_g")
                ),
                "line_amount": (
                    item.get("line_amount") or item.get("ext_price_cny")
                ),
            }
            for item in raw_items
        ]
    for source in sources:
        order = source.get("po_order")
        if not isinstance(order, dict):
            continue
        has_line_fact = any(
            order.get(key) not in (None, "")
            for key in (
                "part_number",
                "description",
                "quantity",
                "quantity_g",
                "delivery_date",
                "requested_delivery_date",
            )
        )
        if not has_line_fact:
            continue
        quantity_g = order.get("quantity_g")
        return [
            {
                "line_no": order.get("line_no"),
                "part_number": order.get("part_number"),
                "item_name": (
                    order.get("item_name")
                    or order.get("product_name")
                    or order.get("description")
                ),
                "spec": order.get("spec") or order.get("description"),
                "quantity": order.get("quantity", quantity_g),
                "unit": (
                    order.get("unit")
                    or ("g" if quantity_g not in (None, "") else None)
                ),
                "requested_delivery_date": (
                    order.get("requested_delivery_date")
                    or order.get("delivery_date")
                ),
                "unit_price": (
                    order.get("unit_price")
                    or order.get("unit_price_cny_per_g")
                ),
                "line_amount": (
                    order.get("line_amount") or order.get("ext_price_cny")
                ),
            }
        ]
    return []


def _return_template(
    classification: str,
    sources: list[dict[str, Any]],
) -> dict[str, Any]:
    stage = {
        "quality_reject": "客户提出退货/扣减",
        "return_dispatch": "退货寄出/物流证据",
    }.get(classification, "退货状态待核对")
    dispatch_status = _first_value(sources, "dispatch_status")
    lifecycle_status = _first_value(sources, "lifecycle_status_label")
    return_waybill = (
        _first_value(sources, "tracking_no", "waybill_no")
        if dispatch_status == "confirmed" or lifecycle_status
        else None
    )
    source_waybill_mentions = _first_value(sources, "source_waybill_mentions")
    if isinstance(source_waybill_mentions, list):
        source_waybill_text = "、".join(
            _dedupe_labels(source_waybill_mentions)
        )
    else:
        source_waybill_text = _clean_text(source_waybill_mentions)
    raw_items = _first_items(sources)
    items = [
        {
            **item,
            "item_name": (
                item.get("item_name")
                or item.get("product_name")
                or item.get("product")
            ),
            "spec": item.get("spec") or item.get("description"),
            "quantity": (
                item.get("quantity")
                if item.get("quantity") not in (None, "")
                else item.get("claimed_quantity")
            ),
            "unit": item.get("unit", item.get("claimed_unit")),
            "gross_weight_g": (
                item.get("gross_weight_g")
                or item.get("original_weight_g")
            ),
            "weight_g": (
                item.get("weight_g")
                or item.get("claimed_weight_g")
                or item.get("reject_weight_g")
                or item.get("rejected_weight_g")
            ),
            "utilization_pct": (
                item.get("utilization_pct")
                or item.get("utilization_percentage")
            ),
            "notes": (
                item.get("notes")
                or item.get("note")
                or item.get("defect_description")
            ),
            "deduction_percentage": item.get(
                "deduction_percentage",
                item.get("claimed_deduction_percentage"),
            ),
            "physical_return_required": (
                "是"
                if item.get("physical_return_required") is True
                else "否"
                if item.get("physical_return_required") is False
                else None
            ),
        }
        for item in raw_items
    ]
    unique_item_po = _unique_item_value(
        raw_items,
        "po_number",
        "po_no",
        "purchase_order_no",
    )
    unique_item_num = _unique_item_value(
        raw_items,
        "shipment_num",
        "num",
        "po_line",
    )
    reason = _return_business_note(
        _first_value(
            sources,
            "reason",
            "notes",
            "quality_reject_business_summary.reason",
            "quality_reject_business_summary.notes",
        )
    )
    field_candidates = [
        _field("业务阶段", stage),
        _field("正式状态", lifecycle_status),
        _field(
            "PO",
            _first_value(sources, "po_number", "po_order.po_number")
            or unique_item_po,
        ),
        _field(
            "NUM",
            _first_value(sources, "shipment_num", "num", "po_line")
            or unique_item_num,
        ),
        _field("装箱单", _first_value(sources, "packing_slip_no", "packing_slip")),
        _field(
            "实际寄出日期",
            _first_value(sources, "dispatch_date", "shipped_at", "dispatch_date_text"),
        ),
        _field("退货运单", return_waybill),
        _field("来源原表运单（用途待核对）", source_waybill_text),
        _field(
            "客户声称重量",
            _first_value(
                sources,
                "claimed_weight_g",
                "rejected_weight_g",
                "quality_reject_g",
                "quality_reject_business_summary.reject_weight_g",
            ),
            suffix="g",
        ),
        _field(
            "我方原发货重量",
            _first_value(sources, "original_shipped_weight_g"),
            suffix="g",
        ),
        _field(
            "实际复称重量",
            _first_value(sources, "actual_received_weight_g"),
            suffix="g",
        ),
        _field(
            "客户声称数量",
            _first_value(sources, "rejected_quantity", "quantity"),
        ),
        _field(
            "客户声称扣减比例",
            _first_value(
                sources,
                "claimed_deduction_percentage",
                "deduction_percentage",
            ),
            suffix="%",
        ),
        _field(
            "实物处理",
            _physical_return_mode_label(
                _first_value(sources, "physical_return_mode", "return_disposition")
            ),
        ),
    ]
    visible_fields, _ = _split_display_fields(field_candidates)
    field_values = {field["label"]: field["value"] for field in visible_fields}
    unresolved: list[str] = []
    if not field_values.get("PO"):
        unresolved.append("PO")
    if not field_values.get("NUM"):
        unresolved.append("NUM")
    if classification == "return_dispatch":
        if not field_values.get("实际寄出日期"):
            unresolved.append("实际寄出日期")
        if not field_values.get("退货运单"):
            unresolved.append("退货运单")
    else:
        has_claimed_measure = any(
            field_values.get(label)
            for label in ("客户声称重量", "客户声称数量", "客户声称扣减比例")
        )
        if not has_claimed_measure:
            unresolved.append("客户退货数量/重量或扣减比例")
        has_physical_return_fact = bool(field_values.get("实物处理")) or any(
            item.get("physical_return_required") in {"是", "否"} for item in items
        )
        if not has_physical_return_fact:
            unresolved.append("是否退回实物")
    if items and any(_is_display_value(item.get("quantity")) for item in items) and not any(
        _is_display_value(item.get("unit")) for item in items
    ):
        unresolved.append("原表数量单位")

    columns = [
        {"field": "item_name", "label": "物料"},
        {"field": "spec", "label": "规格"},
        {"field": "quantity", "label": "原表数量"},
        {"field": "unit", "label": "单位"},
        {"field": "gross_weight_g", "label": "原始重量(g)"},
        {"field": "weight_g", "label": "退货/扣减重量(g)"},
        {"field": "utilization_pct", "label": "利用率(%)"},
        {"field": "deduction_percentage", "label": "扣减比例(%)"},
        {"field": "physical_return_required", "label": "是否退实物"},
        {"field": "notes", "label": "来源明细"},
    ]
    return {
        "title": "退货/扣减",
        "fields": visible_fields,
        "unresolved_fields": _dedupe_labels(unresolved),
        "notes": (
            [{"label": "业务说明", "value": _clean_text(reason, limit=1200)}]
            if _is_display_value(reason)
            else []
        ),
        "items": items,
        "columns": _visible_columns(items, columns),
    }


def _po_template(sources: list[dict[str, Any]]) -> dict[str, Any]:
    items = _po_items(sources)
    unique_delivery_date = _unique_item_value(
        items,
        "requested_delivery_date",
    )
    all_items_have_delivery_date = bool(items) and all(
        _is_display_value(item.get("requested_delivery_date"))
        for item in items
    )
    fields = [
        _field("PO", _first_value(sources, "po_number", "po_order.po_number")),
        _field("客户", _first_value(sources, "customer_name", "po_order.customer")),
        _field(
            "要求交期",
            _first_value(
                sources,
                "requested_delivery_date",
                "po_order.delivery_date",
            )
            or unique_delivery_date
            or ("见下方逐行交期" if all_items_have_delivery_date else None),
        ),
        _field("订单日期", _first_value(sources, "message_date", "po_order.order_date")),
    ]
    unresolved: list[str] = []
    if not items:
        unresolved.append("订单明细")
    else:
        if any(
            not any(
                _is_display_value(item.get(key))
                for key in ("item_name", "spec", "part_number")
            )
            for item in items
        ):
            unresolved.append("产品")
        if any(
            not any(
                _is_display_value(item.get(key))
                for key in ("quantity", "weight_g")
            )
            for item in items
        ):
            unresolved.append("数量/重量")
        if any(
            not _is_display_value(item.get("requested_delivery_date"))
            and not _is_display_value(
                _first_value(
                    sources,
                    "requested_delivery_date",
                    "po_order.delivery_date",
                )
            )
            for item in items
        ):
            unresolved.append("逐行要求交期")
    return {
        "title": "计划订单",
        "fields": fields,
        "unresolved_fields": unresolved,
        "items": items,
        "columns": _visible_columns(items, [
            {"field": "line_no", "label": "行号"},
            {"field": "shipment_num", "label": "NUM"},
            {"field": "item_name", "label": "物料"},
            {"field": "spec", "label": "规格"},
            {"field": "part_number", "label": "料号"},
            {"field": "quantity", "label": "数量"},
            {"field": "unit", "label": "单位"},
            {"field": "requested_delivery_date", "label": "要求交期"},
            {"field": "unit_price", "label": "单价"},
            {"field": "line_amount", "label": "金额"},
        ]),
    }


def _invoice_template(sources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "title": "我方发票及明细",
        "fields": [
            _field("发票号码", _first_value(sources, "invoice_number", "invoice_numbers")),
            _field("开票日期", _first_value(sources, "invoice_date")),
            _field("购方", _first_value(sources, "buyer_name")),
            _field("销方", _first_value(sources, "seller_name")),
            _field("价税合计", _first_value(sources, "total_amount")),
        ],
        "items": _first_items(sources),
        "columns": [
            {"field": "item_name", "label": "项目"},
            {"field": "spec", "label": "规格"},
            {"field": "quantity", "label": "数量"},
            {"field": "unit_price", "label": "单价"},
            {"field": "line_amount", "label": "金额"},
        ],
    }


def _statement_template(sources: list[dict[str, Any]]) -> dict[str, Any]:
    return {
        "title": "对账单",
        "fields": [
            _field("对账结论", _first_value(sources, "summary", "customer_statement_summary")),
            _field("邮件日期", _first_value(sources, "message_date")),
            _field("发件人", _first_value(sources, "sender")),
            _field("需要回复", _first_value(sources, "requires_reply")),
        ],
        "items": [],
        "columns": [],
        "write_policy": "display_only",
    }


def _return_fact_summary(
    classification: str,
    template: dict[str, Any],
) -> str:
    po_number = _template_field_value(template, "PO")
    items = template.get("items") or []
    item_count = len(items)
    quantities = [
        _number_text(item.get("quantity"))
        for item in items
        if isinstance(item, dict) and _is_display_value(item.get("quantity"))
    ]
    subject = (
        "客户要求安排退货寄出"
        if classification == "return_dispatch"
        else "客户提出退货或扣减"
    )
    parts = [subject]
    if po_number:
        parts.append(f"PO {po_number}")
    if item_count:
        parts.append(f"共 {item_count} 条明细")
    summary = "，".join(parts) + "。"
    if quantities:
        quantity_text = "、".join(quantities[:8])
        if "原表数量单位" in (template.get("unresolved_fields") or []):
            summary += f"原表数量为 {quantity_text}，但没有写单位。"
        else:
            summary += f"原表数量为 {quantity_text}。"
    source_waybill_mentions = _template_field_value(
        template,
        "来源原表运单（用途待核对）",
    )
    if source_waybill_mentions:
        summary += f"原表另提到运单 {source_waybill_mentions}，用途待核对。"
    if classification == "return_dispatch":
        missing_dispatch = [
            label
            for label in ("实际寄出日期", "退货运单")
            if label in (template.get("unresolved_fields") or [])
        ]
        if missing_dispatch:
            summary += f"邮件没有提供可确认的{'和'.join(missing_dispatch)}。"
    return _clean_text(summary, limit=800)


def _return_fact_advice(
    classification: str,
    template: dict[str, Any],
) -> str:
    po_number = _template_field_value(template, "PO")
    item_count = len(template.get("items") or [])
    identified = [
        part
        for part in [
            f"PO {po_number}" if po_number else "",
            f"{item_count} 条退货明细" if item_count else "",
        ]
        if part
    ]
    identified_text = "、".join(identified) or "退货请求"
    unresolved = template.get("unresolved_fields") or []
    if classification == "return_dispatch" and any(
        label in unresolved for label in ("实际寄出日期", "退货运单")
    ):
        source_waybill_mentions = _template_field_value(
            template,
            "来源原表运单（用途待核对）",
        )
        source_waybill_note = (
            f"原表提到运单 {source_waybill_mentions}，但尚不能确认它就是本次退货寄件运单；"
            if source_waybill_mentions
            else ""
        )
        return (
            f"已识别 {identified_text}。{source_waybill_note}"
            "补齐实际寄出日期和退货寄件运单证据前，不得把正式退货状态写成“已寄出”。"
        )
    if classification == "return_dispatch":
        return (
            f"已识别 {identified_text} 和物流证据；请由退货 Owner 核对销售关系后推进状态，"
            "关系不唯一时进入 Review。"
        )
    return (
        f"已识别 {identified_text}；请核对客户主张、对应销售和是否退回实物，"
        "关系闭合后再由退货 Owner 写库，歧义项进入 Review。"
    )


def _formal_return_fact_summary(template: dict[str, Any]) -> str:
    po_number = _template_field_value(template, "PO")
    shipment_num = _template_field_value(template, "NUM")
    lifecycle = _template_field_value(template, "正式状态")
    claimed_weight = _template_field_value(template, "客户声称重量")
    original_weight = _template_field_value(template, "我方原发货重量")
    actual_weight = _template_field_value(template, "实际复称重量")
    identity = " / ".join(
        part
        for part in (
            f"PO {po_number}" if po_number else "",
            f"NUM {shipment_num}" if shipment_num else "",
        )
        if part
    )
    parts = [f"{identity} 退货事件" if identity else "退货事件"]
    if lifecycle:
        parts.append(f"正式状态：{lifecycle}")
    if claimed_weight:
        parts.append(f"客户主张 {claimed_weight}")
    if original_weight:
        parts.append(f"我方原发 {original_weight}")
    if actual_weight:
        parts.append(f"实际复称 {actual_weight}")
    return _clean_text("；".join(parts) + "。", limit=800)


def _formal_return_fact_advice(template: dict[str, Any]) -> str:
    lifecycle = _template_field_value(template, "正式状态")
    physical_mode = _template_field_value(template, "实物处理")
    waybill = _template_field_value(template, "退货运单")
    if lifecycle == "已寄出":
        waybill_text = f"退货运单 {waybill} 已登记；" if waybill else ""
        # 退货不另要复称（所有者 12-08）：到仓记了退货入库就自动推进，不再引导“签收后待复称”。
        return f"{waybill_text}等退货实物到仓入库后自动推进。"
    if physical_mode in {"not_required", "不退实物"}:
        return (
            "已关联正式销售关系，本次不退实物；"
            "待核对财务扣减，不写库存、不擅自改应收。"
        )
    return "已关联正式退货事件；按 Owner 状态继续处理，歧义项保留 Review。"


def _po_fact_summary(template: dict[str, Any]) -> str:
    po_number = _template_field_value(template, "PO")
    items = [
        item
        for item in template.get("items") or []
        if isinstance(item, dict)
    ]
    parts: list[str] = []
    for item in items:
        name = _clean_text(item.get("item_name") or item.get("part_number"))
        quantity = _number_text(item.get("quantity"))
        unit = _clean_text(item.get("unit"))
        due_date = _clean_text(item.get("requested_delivery_date"))
        if not name or quantity == "未识别/待核对":
            continue
        label = f"{name} {quantity}{unit}"
        if due_date:
            label += f"（{due_date}）"
        if item.get("fulfillment_policy") == "supplement_no_fulfillment":
            label += "，补单不重复发货"
        parts.append(label)
    prefix = f"PO {po_number}" if po_number else "计划订单"
    if not parts:
        return f"{prefix} 的逐行计划仍待核对。"
    return _clean_text(
        f"{prefix} 共 {len(parts)} 条计划：" + "；".join(parts) + "。",
        limit=800,
    )


def _po_fact_advice(template: dict[str, Any]) -> str:
    unresolved = template.get("unresolved_fields") or []
    if unresolved:
        return "计划订单仍有未闭合字段，请核对原始 PDF 后再由正式 Owner 写库。"
    has_no_fulfillment = any(
        isinstance(item, dict)
        and item.get("fulfillment_policy") == "supplement_no_fulfillment"
        for item in template.get("items") or []
    )
    suffix = "；补单/无需二次发货的行不重复安排" if has_no_fulfillment else ""
    return f"PO 原始附件的逐行物料、克重和交期已闭合{suffix}。"


def build_mail_presentation(
    message: MailRecord,
    *,
    canonical_payload: dict[str, Any] | None = None,
    persisted: MessagePresentation | None = None,
    related_entities: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build one non-empty mail presentation without invoking a model."""

    saved = read_persisted_presentation_payload(persisted)
    if saved and str(message.agent_status or "") in FAILURE_AGENT_STATUSES:
        saved = dict(saved)
        saved.pop("content_hash", None)
        resolved_related_entities = (
            related_entities
            if isinstance(related_entities, dict)
            else saved.get("related_entities")
            if isinstance(saved.get("related_entities"), dict)
            else {}
        )
        if resolved_related_entities:
            saved["related_entities"] = resolved_related_entities
        formal_return_cases = resolved_related_entities.get("return_cases")
        if isinstance(formal_return_cases, list) and formal_return_cases:
            saved["category"] = "return"
            saved["category_label"] = CATEGORY_LABELS["return"]
            saved["classification"] = (
                saved.get("classification")
                if saved.get("classification") in {"quality_reject", "return_dispatch"}
                else "quality_reject"
            )
            saved["template"] = _return_template(
                str(saved["classification"]),
                [dict(item) for item in formal_return_cases if isinstance(item, dict)],
            )
            saved["content_status"] = "formal_owner_readback"
            saved["fallback_level"] = "formal"
        saved = _sanitize_persisted_display(saved)
        saved["technical"] = _technical_payload(message)
        saved["last_good_preserved"] = True
        saved["content_hash"] = hashlib.sha256(
            json.dumps(saved, ensure_ascii=False, sort_keys=True, default=str).encode(
                "utf-8"
            )
        ).hexdigest()
        return saved

    classification, sources, content_status = _presentation_sources(
        message,
        canonical_payload=canonical_payload,
    )
    resolved_related_entities = (
        related_entities
        if isinstance(related_entities, dict)
        else saved.get("related_entities")
        if isinstance(saved.get("related_entities"), dict)
        else {}
    )
    formal_return_cases = resolved_related_entities.get("return_cases")
    if isinstance(formal_return_cases, list) and formal_return_cases:
        sources = [
            dict(item) for item in formal_return_cases if isinstance(item, dict)
        ] + sources
        if classification not in {"quality_reject", "return_dispatch"}:
            classification = "quality_reject"
        content_status = "formal_owner_readback"
    category = CLASSIFICATION_CATEGORIES.get(classification, "other")
    sales_plans = [
        dict(item) for item in resolved_related_entities.get("sales_plans") or [] if isinstance(item, dict)
    ]
    if category == "po_order" and sales_plans:
        # 订单邮件已由销售计划负责方记成计划单：展示读这封邮件的计划单。
        po_numbers = sorted({str(plan.get("order_no") or "").strip() for plan in sales_plans} - {""})
        if po_numbers:
            plan_source = {
                "po_number": "、".join(po_numbers),
                "customer_name": next(
                    (str(plan.get("customer_name") or "") for plan in sales_plans if plan.get("customer_name")),
                    "",
                ),
                "message_date": message.received_at.date().isoformat() if message.received_at else None,
                "items": [
                    {
                        "shipment_num": str(plan.get("batch_no") or ""),
                        "item_name": str(plan.get("product_name") or ""),
                        "spec": str(plan.get("spec_hint") or ""),
                        "quantity": plan.get("planned_quantity"),
                        "quantity_g": plan.get("planned_quantity"),
                        "unit": str(plan.get("planned_unit") or "g"),
                        "requested_delivery_date": str(plan.get("business_date") or ""),
                        "sales_plan_document_id": plan.get("document_id"),
                    }
                    for plan in sorted(sales_plans, key=lambda item: str(item.get("source_ref") or ""))
                ],
            }
            if content_status == "formal_owner_readback":
                sources.append(plan_source)
            else:
                sources.insert(0, plan_source)
                content_status = "formal_plan_readback"
    if category == "return":
        source_po_numbers = find_customer_po_numbers(
            message.subject,
            mail_display_body_text(message),
            " ".join(
                str(item.attachment_name or "")
                for item in message.__dict__.get("attachments") or []
            ),
        )
        if len(source_po_numbers) == 1:
            source_identifier = {
                "po_number": source_po_numbers[0],
                "source_identifier_basis": "mail_body_or_attachment_name",
            }
            if content_status == "formal_owner_readback":
                sources.append(source_identifier)
            else:
                sources.insert(0, source_identifier)
        source_waybill_mentions = _source_waybill_mentions(message)
        if source_waybill_mentions:
            sources.append({"source_waybill_mentions": source_waybill_mentions})
    understanding = next(
        (
            source.get("mail_understanding")
            for source in sources
            if isinstance(source.get("mail_understanding"), dict)
        ),
        {},
    )
    if category == "return":
        template = _return_template(classification, sources)
    elif category == "po_order":
        template = _po_template(sources)
    elif category == "invoice":
        template = _invoice_template(sources)
    elif category == "customer_statement":
        template = _statement_template(sources)
    else:
        template = _other_template(sources)
    template = _compact_template(template)
    if category == "return":
        if content_status == "formal_owner_readback":
            generated_summary = _formal_return_fact_summary(template)
            generated_advice = _formal_return_fact_advice(template)
        else:
            generated_summary = _return_fact_summary(classification, template)
            generated_advice = _return_fact_advice(classification, template)
    elif category == "po_order":
        generated_summary = _po_fact_summary(template)
        generated_advice = _po_fact_advice(template)
    else:
        generated_summary = ""
        generated_advice = ""
    formal_summary_priority = (
        generated_summary
        if content_status
        in {
            "formal_owner_readback",
            "formal_plan_readback",
        }
        else ""
    )
    formal_advice_priority = (
        generated_advice
        if content_status
        in {
            "formal_owner_readback",
            "formal_plan_readback",
        }
        else ""
    )
    current_reply = _first_display_text(
        understanding.get("current_reply_zh"),
        mail_display_body_text(message),
        limit=4000,
    )
    headline = _first_display_text(
        formal_summary_priority,
        _first_value(sources, "business_summary_zh", "summary"),
        understanding.get("one_line_conclusion_zh"),
        generated_summary,
        message.agent_summary,
        message.subject,
        f"邮件 #{message.id}",
        limit=240,
    )
    source_summary = _first_display_text(
        _first_value(sources, "summary", "business_summary_zh"),
        understanding.get("counterparty_intent_zh"),
        understanding.get("current_reply_zh"),
        generated_summary,
        current_reply,
        message.subject,
        limit=800,
    )
    ai_advice = _first_display_text(
        formal_advice_priority,
        _first_value(
            sources,
            "ai_advice",
            "ai_advice_zh",
            "suggested_action_zh",
            "business_next_step_zh",
        ),
        understanding.get("requested_action_zh"),
        understanding.get("suggested_reply_zh"),
        generated_advice,
        "请查看原文和附件，确认是否需要后续业务处理。",
        limit=600,
    )
    # 待人工确认的邮件：ai_advice 即“待确认原因”，用 review 翻译口的人话主句。
    pending_review_reason = _pending_business_review_reason_zh(message)
    if pending_review_reason:
        ai_advice = pending_review_reason

    formal_links = [
        {
            "id": link.id,
            "business_type": link.business_type,
            "business_key": link.business_key,
            "status": link.status,
        }
        for link in sorted(
            mail_links_for(message),
            key=lambda row: row.id,
        )
    ]
    payload: dict[str, Any] = {
        "schema_version": PRESENTATION_SCHEMA_VERSION,
        "source": {
            "channel": "mail",
            "id": message.id,
            "received_at": message.received_at.isoformat() if message.received_at else None,
            "sender": _first_text(message.from_name, message.from_email, "发件人未识别"),
            "subject": _first_text(message.subject, "无主题邮件"),
        },
        "category": category,
        "category_label": CATEGORY_LABELS[category],
        "classification": classification or "unknown",
        "headline": headline or "邮件内容待核对",
        "ai_advice": ai_advice,
        "source_summary": source_summary or "邮件正文未能提炼，请查看原文或附件。",
        "source_excerpt": {
            "summary": source_summary or "邮件正文未能提炼，请查看原文或附件。",
            "original_available": bool(message.body_text or message.body_html),
            "original_text": current_reply,
        },
        "template": template,
        "formal_links": formal_links,
        "technical": _technical_payload(message),
        "content_status": content_status,
        "fallback_level": (
            "source"
            if content_status == "source_fallback"
            else "agent"
            if content_status == "agent_observation"
            else "formal"
        ),
        "last_good_preserved": False,
    }
    if resolved_related_entities:
        payload["related_entities"] = resolved_related_entities
    payload["content_hash"] = hashlib.sha256(
        json.dumps(payload, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    ).hexdigest()
    return payload
