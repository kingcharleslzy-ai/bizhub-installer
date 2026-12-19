"""物流模块业务服务."""

from __future__ import annotations

import asyncio
from backend.config import settings
import json
import logging
import os
import re
import unicodedata
from collections import defaultdict
from datetime import timezone
from datetime import date as date_type
from datetime import datetime, time as time_type, timedelta
from decimal import Decimal, InvalidOperation
from html import escape, unescape
from pathlib import Path
from types import SimpleNamespace
from typing import Any, Iterable

from sqlalchemy.ext.asyncio import AsyncSession

from backend.kernel.runtime.public import (
    MONEY,
    fold_waybill_text,
    once_per_read,
    parse_decimal_text,
    parse_measure,
    quantize_decimal,
    read_request_scope,
)
from backend.modules.sales.public import return_writes
from backend.modules.platform.source_ingress.public import message_store
from backend.modules.platform.source_ingress.public import SourceMessage
from .public import (
    logistics_todo_config,
    require_logistics_module_enabled,
)
from backend.kernel.runtime.public import utc_time
from backend.timeutils import utc_now

logger = logging.getLogger(__name__)
from .logistics_presentation import CANCELLED_SHIPMENT_STATUS_TEXTS
from . import erpnext_shipments
from backend.modules.platform.operations.public import ErpClient
from backend.kernel.runtime.public import canonical_waybill, find_waybills, waybill_from_digits
from backend.modules.master_data.public import lookup, normalize_identity as normalize_master_text, run_standard_read
from backend.modules.platform.agent_runtime.public import owner_threshold


from backend.kernel.runtime.public import canonical_decimal_text

from backend.modules.material_inventory.public import logistics_policy
from backend.modules.material_inventory.public import ReceivingAttribution

# A labelled bare digit run; ``waybill_from_digits`` decides whether its
# length is a configured carrier's waybill.
BARE_SF_WAYBILL_CONTEXT_RE = re.compile(
    r"(顺丰.{0,12}(?:单号|运单号|运单|快递单号)|(?:运单|快递|物流)单号|tracking[_\s-]*no|waybill[_\s-]*no)"
    r"[^0-9A-Z]{0,30}((?:\d[ \t]*)*\d)(?![ \t]*\d)",
    re.IGNORECASE,
)
WECHAT_SALES_SHIPPING_SOURCE = "wechat_sales_shipping_form"
SF_LAAS_PAGE_SOURCE = "sf_laas_page"
SF_EXTERNAL_ROUTE_SOURCE = "sf_external_route_query"
# 运单来源码的中文名（卡片等显示用，原值不变）。
LOGISTICS_SOURCE_LABELS = {
    SF_LAAS_PAGE_SOURCE: "顺丰企业平台采集",
    "sf_order_export": "顺丰企业平台导出",
    SF_EXTERNAL_ROUTE_SOURCE: "外部顺丰路由补录",
    "sf_route_query": "顺丰路由查询",
    WECHAT_SALES_SHIPPING_SOURCE: "微信销售发货单",
}


def logistics_source_label(source: str | None) -> str:
    value = str(source or "").strip()
    if not value:
        return "来源未采集"
    # 没登记中文名的来源原样显示，不归并成笼统说法。
    return LOGISTICS_SOURCE_LABELS.get(value, value)
SF_EXTERNAL_ROUTE_SERVICE_CODE = "EXP_RECE_SEARCH_ROUTES"
SF_EXTERNAL_ROUTE_ENRICHMENT_STATUS_ENV = "BIZHUB_SF_EXTERNAL_ROUTE_ENRICHMENT_STATUS_PATH"
DEFAULT_SF_EXTERNAL_ROUTE_LOCAL_STATUS_PATH = settings.deploy_path(
    "data", "local-health", "sf_external_route_sync.json"
)
DEFAULT_SF_EXTERNAL_ROUTE_ENRICHMENT_STATUS_PATH = settings.deploy_path(
    "data", "local-health", "sf_laas_login_health.json"
)
BUSINESS_TIMEZONE = timezone(timedelta(hours=8))
WAYBILL_MISSING_FIRST_CHECK_TIME = time_type(17, 0)
WAYBILL_MISSING_LATE_CHECK_TIME = time_type(18, 0)
WAYBILL_MISSING_NEXT_DAY_CHECK_TIME = time_type(8, 0)
WAYBILL_MISSING_SYNC_POLICY = "before_17_check_17_after_17_check_18_after_18_next_morning"
SF_SENDING_ATTRIBUTION_GRACE_POLICY = "sf_order_time_plus_1h"
# 销售发货群的来源还在识别、重读、隔离或待审：寄件归属归它办完时入账的那一步（入账当场按同号挂运单），
# 物流不另报一条。图片来源的运单号只在图里，排队重读时消息上的文字也会被清掉，所以按群里同时段有没有
# 没办完的来源判断，不只看消息文字里有没有这个单号。
WAYBILL_AGENT_WORKFLOW_STATUSES = frozenset(
    {
        "agent_pending",
        "pending",
        "pending_review",
        "processing",
        "semantic_quarantined",
    }
)
IGNORED_WAYBILL_PARSE_STATUSES = {"skipped", "ignored"}
BUSINESS_SHIPMENT_MISSING_WAYBILL = "business_shipment_missing_waybill"
NON_BUSINESS_SHIPMENT_MARKERS = (
    "non_business_shipment=true",
    "shipment_scope=non_business",
    "shipment_scope=personal",
    "bizhub_ignore_logistics_anomaly=true",
)
NON_BUSINESS_SHIPMENT_PRIMARY_MARKER = "non_business_shipment=true"
NON_BUSINESS_SHIPMENT_SCOPES = {"personal", "non_business"}
# 人工确认已收到：正式记录在 ERPNext 运单的人工签收栏；顺丰同步重写备注时保活这些标记 token。
MANUAL_DELIVERED_ACTIVE_MARKER_PREFIXES = (
    "manual_delivered=",
    "manual_delivered_at=",
    "delivery_confirmed_by=",
)
MANUAL_DELIVERED_REVOKED_MARKER_PREFIXES = (
    "manual_delivered_revoked=",
    "manual_delivered_revoked_at=",
    "manual_delivered_revoked_by=",
)
MANUAL_DELIVERED_MARKER_PREFIXES = (
    *MANUAL_DELIVERED_ACTIVE_MARKER_PREFIXES,
    *MANUAL_DELIVERED_REVOKED_MARKER_PREFIXES,
)
MANUAL_DELIVERED_PRIMARY_MARKER = "manual_delivered=true"
MANUAL_DELIVERED_STATUS_TEXT = "已收到（人工确认）"
# 客户退货寄件人归属（customer 角色 only；processor/supplier 是外发加工回件不是退货）。
CUSTOMER_RETURN_ATTRIBUTION_SOURCE_TYPE = "customer_return_attribution"
CUSTOMER_RETURN_ATTRIBUTION_CONFIDENCE = "customer_return_sender_contact"
CUSTOMER_RETURN_ATTRIBUTION_PENDING_CONFIDENCE = "customer_return_sender_contact_pending"
SHIPMENT_DIRECTION_SENDING = "sending"
SHIPMENT_DIRECTION_RECEIVING = "receiving"
SHIPMENT_DIRECTION_PENDING = "pending"
# 运单业务种类固定枚举（用户 2026-10-04 拍板）：前端类别标签按它显示，
# 不再从业务摘要文字开头猜。
SHIPMENT_BUSINESS_KIND_CUSTOMER_RETURN = "customer_return"
SHIPMENT_BUSINESS_KIND_PRIVATE = "private"
SHIPMENT_BUSINESS_KIND_OTHER = "other"
SHIPMENT_SUMMARY_ATTRS = (
    "sf_order_id",
    "customer_order_no",
    "monthly_account",
    "pay_method",
    "product_type",
    "cargo_name",
    "sender_name",
    "sender_phone_masked",
    "sender_address",
    "receiver_name",
    "receiver_phone_masked",
    "receiver_address",
    "status_code",
    "status_text",
    "route_remark",
    "order_time",
    "pickup_time",
    "signed_time",
    "freight_fee",
    "weight_kg",
)
SHIPMENT_OUT_ATTRS = (
    "id",
    "carrier",
    "waybill_no",
    "sf_order_id",
    "customer_order_no",
    "monthly_account",
    "pay_method",
    "product_type",
    "cargo_name",
    "sender_name",
    "sender_phone_masked",
    "sender_address",
    "receiver_name",
    "receiver_phone_masked",
    "receiver_address",
    "status_code",
    "status_text",
    "route_remark",
    "order_time",
    "pickup_time",
    "signed_time",
    "latest_event_time",
    "freight_fee",
    "weight_kg",
    "source",
    "created_at",
    "updated_at",
)


def _compact_text(value: str | None) -> str:
    return re.sub(r"\s+", "", str(value or ""))


def classify_shipment_direction(receiver_address: str | None, *, keywords=None) -> str:
    """地址兜底方向判定（仅看收件地址关键词）。

    用户 2026-10-04 拍板：寄出/收到先看关联业务，没有关联再看地址。运单的
    业务方向由 ERPNext 运单按正式业务单据归属；
    本函数保留为无关联时的地址兜底，也被回程/退货归属的地址闸门按原语义引用，不改为业务优先。
    """

    text = _compact_text(receiver_address)
    if not text:
        return SHIPMENT_DIRECTION_PENDING
    if keywords is None:
        keywords = logistics_policy().receiving_address_keywords
    if any(keyword in text for keyword in keywords):
        return SHIPMENT_DIRECTION_RECEIVING
    return SHIPMENT_DIRECTION_SENDING


def shipment_direction_label(direction: str) -> str:
    if direction == SHIPMENT_DIRECTION_RECEIVING:
        return "收货"
    if direction == SHIPMENT_DIRECTION_PENDING:
        return "待判断"
    return "发货"


async def _sales_logistics_notes():
    """物流异常起算日（5 月 1 日）起出到客户的 ERPNext 发货单，带没记运单的（搬迁补成的老发货单也在里面；
    不走顺丰、自提、别家快递的由发货单上记的物流要求认，见 ``delivery_note_needs_no_waybill``）。"""
    from backend.modules.sales_settlement.public import SalesWaybillUnavailable, delivery_note_logistics_rows

    start = datetime.fromisoformat(logistics_policy().anomaly_start).date()

    async def load():
        return await delivery_note_logistics_rows(start=start, include_untracked=True)

    try:
        return await once_per_read("sales_logistics_notes", start, load)
    except SalesWaybillUnavailable:
        logger.warning("无法读取 ERPNext 发货单运单", exc_info=True)
        return []


def normalize_waybill(value: str | None) -> str:
    """运单号折叠统一走 identifier_grammar（NFKC、大写、去空白与连字符）。

    与 ``canonical_waybill`` 同一份折叠写法：校验（是否配置内承运商格式）仍由
    ``canonical_waybill`` 判，两套口径并一后不再自写正则。
    """

    if not value:
        return ""
    return fold_waybill_text(value)


def extract_waybill_numbers(value: Any) -> list[str]:
    if value is None:
        return []
    if isinstance(value, (dict, list, tuple)):
        text = _json_dumps(value)
    else:
        text = str(value)
    waybills = find_waybills(text)
    for match in BARE_SF_WAYBILL_CONTEXT_RE.finditer(text):
        label = match.group(1)
        context = text[max(0, match.start() - 120):match.end() + 120]
        if "顺丰" not in label and "顺丰" not in context and "sf" not in context.lower():
            continue
        if waybill := waybill_from_digits(match.group(2)):
            waybills.append(waybill)
    return sorted(set(waybills))


def _json_dumps(value: Any) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, sort_keys=True)


def _parse_datetime(value: str | None) -> datetime | None:
    if not value:
        return None
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    text = str(value).strip()
    if not text:
        return None
    text = text.replace("T", " ").replace("/", "-")
    if text.endswith("Z"):
        text = text[:-1]
    text = re.sub(r"\.\d+(?=$|[+-])", "", text)
    text = re.sub(r"([+-]\d{2}):?(\d{2})$", "", text).strip()
    for fmt, width in (
        ("%Y-%m-%d %H:%M:%S", 19),
        ("%Y-%m-%d %H:%M", 16),
        ("%Y-%m-%d", 10),
    ):
        if len(text) < width:
            continue
        try:
            return datetime.strptime(text[:width], fmt)
        except ValueError:
            continue
    return None
def _parse_fee(value: Any) -> Decimal | None:
    """Strict money text: only a ``¥`` prefix or ``元`` suffix may surround the number."""

    text = unicodedata.normalize("NFKC", str(value if value is not None else "")).strip()
    text = re.sub(r"\s*元$", "", re.sub(r"^¥\s*", "", text))
    return quantize_decimal(parse_decimal_text(text), MONEY)


def _parse_weight_kg(value: Any) -> Decimal | None:
    return parse_measure(value, target_unit="kg")


def _mask_phone(value: str | None) -> str | None:
    if not value:
        return None
    text = str(value).strip()
    if "****" in text:
        return text
    digits = re.sub(r"\D", "", text)
    if len(digits) < 7:
        return text
    return f"{digits[:3]}****{digits[-4:]}"


def _set_if_present(row: SimpleNamespace, attr: str, value: Any) -> None:
    if value is None:
        return
    if isinstance(value, str) and not value.strip():
        return
    setattr(row, attr, value)


def _apply_shipment_summary(
    row: SimpleNamespace,
    summary: dict[str, Any],
    *,
    source: str,
    now: datetime,
) -> None:
    summary_latest = summary.get("latest_event_time")
    can_update_status = (
        summary_latest is None
        or row.latest_event_time is None
        or summary_latest >= row.latest_event_time
    )
    preserved_non_business_markers = _non_business_markers_from_text(
        _business_waybill_text(row.route_remark, row.customer_order_no, row.raw_summary_json)
    )
    # 人工确认已收到/撤销标记同样只活在 route_remark，同步重写后必须补回。
    preserved_markers = list(reversed(dict.fromkeys(reversed([
        *preserved_non_business_markers,
        *_manual_delivered_marker_tokens(row.route_remark),
    ]))))
    for attr in SHIPMENT_SUMMARY_ATTRS:
        if attr in {"status_code", "status_text", "route_remark"} and not can_update_status:
            continue
        _set_if_present(row, attr, summary.get(attr))
    route_remark = str(row.route_remark or "").strip()
    marker_ids = {
        _shipment_marker_identity(token)
        for token in re.split(r"[；;]", route_remark)
        if _shipment_marker_identity(token) is not None
    }
    missing_markers = [
        marker for marker in preserved_markers
        if _shipment_marker_identity(marker) not in marker_ids
    ]
    conflicting_markers = [
        marker for marker in preserved_markers
        if any(
            identity[0] == _shipment_marker_identity(marker)[0]
            and identity != _shipment_marker_identity(marker)
            for identity in marker_ids
        )
    ]
    additions = list(dict.fromkeys([*missing_markers, *conflicting_markers]))
    if additions:
        # legacy 无事件时按末个有效值读；新观察中的冲突 token 不能改人工事实。
        route_remark = "；".join([route_remark, *additions]).strip("；")
    # 只收敛等价的已知 token，姓名、原因及同键不同值均保留原文。
    row.route_remark = _deduplicate_shipment_markers(route_remark) or row.route_remark
    if summary_latest is not None:
        if row.latest_event_time is None or summary_latest >= row.latest_event_time:
            row.latest_event_time = summary_latest
    row.raw_summary_json = _json_dumps(summary)
    # 外部路由追踪资格是稳定身份：稀疏观察（运费查询、旧路由补录）只补字段，
    # 不得把 source 覆写成其他观察来源而丢掉续查选集。
    if row.source != SF_EXTERNAL_ROUTE_SOURCE or source == SF_EXTERNAL_ROUTE_SOURCE:
        row.source = source
    row.updated_at = now


def _summary_from_laas_order(order: dict[str, Any], waybill_no: str) -> dict[str, Any]:
    order_time = _parse_datetime(order.get("order_time"))
    pickup_time = _parse_datetime(order.get("pickup_time"))
    signed_time = _parse_datetime(order.get("signed_time"))
    latest_event_time = (
        _parse_datetime(order.get("latest_event_time"))
        or signed_time
        or pickup_time
        or order_time
    )
    raw = order.get("raw")
    return {
        "waybill_no": waybill_no,
        "sf_order_id": order.get("sf_order_id"),
        "customer_order_no": order.get("customer_order_no") or order.get("source_order_no"),
        "source_order_no": order.get("source_order_no"),
        "monthly_account": order.get("monthly_account"),
        "pay_method": order.get("pay_method"),
        "product_type": order.get("product_type"),
        "cargo_name": order.get("cargo_name"),
        "sender_name": order.get("sender_name"),
        "sender_phone_masked": _mask_phone(order.get("sender_phone")),
        "sender_address": order.get("sender_address"),
        "receiver_name": order.get("receiver_name"),
        "receiver_phone_masked": _mask_phone(order.get("receiver_phone")),
        "receiver_address": order.get("receiver_address"),
        "status_code": order.get("status_code"),
        "status_text": order.get("status_text"),
        "route_remark": order.get("route_remark"),
        "order_time": order_time,
        "pickup_time": pickup_time,
        "signed_time": signed_time,
        "latest_event_time": latest_event_time,
        "freight_fee": _parse_fee(order.get("freight_fee")),
        "weight_kg": _parse_weight_kg(order.get("weight_kg")),
        "raw": raw if isinstance(raw, dict) else None,
    }


async def upsert_sf_laas_orders(
    db: AsyncSession,
    *,
    orders: list[dict[str, Any]],
    source: str = SF_LAAS_PAGE_SOURCE,
) -> dict[str, Any]:
    require_logistics_module_enabled()
    now = utc_now()
    clean_source = (source or SF_LAAS_PAGE_SOURCE).strip()[:80] or SF_LAAS_PAGE_SOURCE
    result = await erpnext_shipments.import_orders(
        ErpClient.from_settings(), orders=orders, source=clean_source, now=now,
    )
    result["sales_return_cases"] = await _sync_signed_returns(
        db, waybill_nos=result["waybills"], shipment_observations=result.pop("shipment_observations"),
    )
    # 配置的回程件导入后自动归，先于退货件。
    result["platinum_return_attributions"] = await receiving_owner().sync(
        db, waybill_nos=result["waybills"],
    )
    result["customer_return_attributions"] = await sync_customer_return_sender_attributions(
        db, waybill_nos=result["waybills"],
    )
    result["business_fields"] = await classify_unattributed_erpnext_shipments(
        db, ErpClient.from_settings(), waybill_nos=result["waybills"], include_other=True,
    )
    return result


async def _sync_signed_returns(db, **kwargs):
    return await logistics_policy().sync_signed_returns(db, **kwargs)


async def load_sales_return_case_bound_waybills(
    db: AsyncSession,
    waybill_nos: list[str] | None = None,
) -> set[str]:
    clean_waybills = {normalize_waybill(value) for value in waybill_nos or () if normalize_waybill(value)}
    if waybill_nos is not None and not clean_waybills:
        return set()
    return await return_writes.bound_waybills(db, clean_waybills if waybill_nos is not None else None)


async def collect_sales_return_route_candidates(db: AsyncSession) -> list[dict[str, Any]]:
    """非终态实物退货的外部路由查询候选，含 case 证据字段。

    判据与调度器一致：lifecycle 开放（reported/accepted/in_transit）、
    physical_return_mode 不是 not_required、完整 SF 单号，且对应运单尚无
    签收记录（signed_time 为空）。不依赖微信图片解析或 Review 通过。
    """

    rows = await return_writes.open_physical_waybill_cases(db)
    candidates: dict[str, dict[str, Any]] = {}
    for row in rows:
        waybill_no = str(row.waybill_no or "").strip().upper()
        if canonical_waybill(waybill_no) != waybill_no:
            continue
        candidates[waybill_no] = {
            "waybill_no": waybill_no,
            "case_id": int(row.id),
            "customer_name": row.customer_name,
            "po_number": row.po_number,
            "lifecycle_status": row.lifecycle_status,
            "physical_return_mode": row.physical_return_mode,
            "created_at": row.created_at,
        }
    if not candidates:
        return []
    docs = await erpnext_shipments.list_shipments(
        ErpClient.from_settings(), waybills=candidates, filters=[["carrier", "=", "sf"]],
    )
    resolved = {
        doc["awb_number"] for doc in docs
        if doc.get(erpnext_shipments.TIMES["signed_time"]) or erpnext_shipments.manual_info(doc)
    }
    return [candidates[number] for number in sorted(candidates.keys() - resolved)]


def _sales_return_external_route_anomaly(
    case: dict[str, Any],
    attempt: dict[str, Any] | None,
) -> dict[str, Any]:
    waybill_no = case["waybill_no"]
    attempt_evidence = _external_route_attempt_evidence(attempt)
    recipient = logistics_policy().external_route.recipient or "外部加工方"
    return {
        "type": "external_sf_route_missing",
        "severity": "info",
        "label": f"退货外部路由待补 · {waybill_no}",
        "detail": (
            "正式退货case已绑定该顺丰退货运单且尚未签收；"
            "外部路由查询按运单绑定的电话尾号执行，未配置尾号则不查询、"
            f"不沿用{recipient}默认号码。当前状态：{attempt_evidence['route_query_status_label']}。"
        ),
        "waybill_no": waybill_no,
        "carrier": "sf",
        "business_time": _as_business_naive_datetime(case.get("created_at")),
        "shipment_id": None,
        "source_message_id": None,
        "related_path": "/logistics",
        "evidence": {
            "sales_return_case_id": case["case_id"],
            "direction_label": shipment_direction_label(SHIPMENT_DIRECTION_RECEIVING),
            "customer_name": case["customer_name"],
            "po_number": case["po_number"],
            "lifecycle_status": case["lifecycle_status"],
            "physical_return_mode": case["physical_return_mode"],
            "external_route_source": SF_EXTERNAL_ROUTE_SOURCE,
            **attempt_evidence,
        },
    }


def shipment_to_out(
    row: SimpleNamespace,
    business_product_summary: str | None = None,
    *,
    sales_return_bound: bool = False,
    business_fields: dict[str, Any] | None = None,
    manual_delivered_info: dict[str, Any] | None = None,
) -> dict[str, Any]:
    item = {attr: getattr(row, attr) for attr in SHIPMENT_OUT_ATTRS}
    if sales_return_bound:
        # 精确退货关系决定方向为客户退回（收货），即使外部路由未返回地址，
        # 也不套用外部寄件的默认。
        item["receiver_name"] = item["receiver_name"] or logistics_policy().external_route.sender
        direction = SHIPMENT_DIRECTION_RECEIVING
    else:
        if row.source == SF_EXTERNAL_ROUTE_SOURCE:
            item["sender_name"] = item["sender_name"] or logistics_policy().external_route.sender
            item["receiver_name"] = item["receiver_name"] or logistics_policy().external_route.recipient
            item["receiver_address"] = item["receiver_address"] or logistics_policy().external_route.address
            business_product_summary = business_product_summary or logistics_policy().terms.stock_summary
        if business_fields is not None:
            direction = business_fields["direction"]
        else:
            direction = classify_shipment_direction(item["receiver_address"])
    item["business_product_summary"] = business_product_summary
    item["direction"] = direction
    item["direction_label"] = shipment_direction_label(direction)
    item["business_kind"] = (business_fields or {}).get("business_kind")
    item["counterparty_name"] = (business_fields or {}).get("counterparty_name") or ""
    manual = manual_delivered_info
    item["manual_delivered"] = manual is not None
    item["manual_delivered_at"] = manual["delivered_at"] if manual else None
    item["delivery_confirmed_by"] = manual["confirmed_by"] if manual else None
    if manual is not None and not item["signed_time"]:
        # 顺丰没给真实签收时，人工确认决定展示口径：状态说“已收到（人工
        # 确认）”，并把生效签收时间对外置为人工收到日期，让现有页面的
        # “还在路上/很久没更新”提醒与已签收计数把它当已收到。只改输出，
        # 不写顺丰同步列；顺丰后来签收则以真实 signed_time 为准。
        item["status_text"] = MANUAL_DELIVERED_STATUS_TEXT
        if manual["delivered_at"]:
            delivered_date = _parse_manual_delivered_date(manual["delivered_at"] or "")
            item["signed_time"] = datetime.strptime(delivered_date, "%Y-%m-%d")
    from .logistics_presentation import shipment_presentation

    item["presentation"] = shipment_presentation(item)
    return item


async def shipments_out(db: AsyncSession, rows: list[SimpleNamespace]) -> list[dict[str, Any]]:
    """The one read of shipment rows for every surface (list, write readbacks, card)."""

    return_bound = await load_sales_return_case_bound_waybills(db, [row.waybill_no for row in rows])
    return [
        shipment_to_out(row, (row.return_attribution or {}).get("product_summary"),
                        sales_return_bound=row.waybill_no in return_bound, manual_delivered_info=row.manual_info)
        for row in rows
    ]


def _clean_summary_part(value: Any) -> str:
    return re.sub(r"\s+", " ", str(value or "").strip())


def _quantity_with_unit(quantity: str | None, *, default_unit: str) -> str:
    text = _clean_summary_part(quantity)
    if not text:
        return ""
    if re.search(r"(片|块|个|克|g|kg)$", text, re.IGNORECASE):
        return text
    return f"{text}{default_unit}"


def _summary_number(value: Any) -> str:
    try:
        number = Decimal(str(value))
    except (InvalidOperation, TypeError, ValueError):
        return _clean_summary_part(value)
    return canonical_decimal_text(number, signed_zero=True)


def _subcontract_product_summary(row: Any) -> str:
    product = _clean_summary_part(getattr(row, logistics_policy().terms.subcontract_product_field))
    spec = _clean_summary_part(row.spec)
    quantity = _quantity_with_unit(str(row.sent_quantity), default_unit=logistics_policy().terms.subcontract_unit)
    details = " ".join(part for part in (f"{product}{spec}" if product or spec else "", quantity) if part)
    return f"{logistics_policy().terms.subcontract_summary} {details}".strip()


def _sales_return_product_summary(row: Any) -> str:
    item_ids = [
        _clean_summary_part(getattr(item, logistics_policy().terms.return_item_identifier, None)).upper()
        for item in row.items
        if _clean_summary_part(getattr(item, logistics_policy().terms.return_item_identifier, None))
    ]
    subject = "、".join(dict.fromkeys(item_ids)) or _clean_summary_part(
        row.product_name
    )
    weight = row.actual_received_weight_g or row.claimed_weight_g
    weight_text = (
        _quantity_with_unit(_summary_number(weight), default_unit="g")
        if weight is not None
        else ""
    )
    return " · ".join(
        part for part in (f"客户退货 {subject}".strip(), weight_text) if part
    )


def _append_unique(values: list[str], value: str | None) -> None:
    text = _clean_summary_part(value)
    if text and text not in values:
        values.append(text)


def _native_logistics_source_message(label):
    source = str(label or "").split(":")
    return int(source[2]) if len(source) > 2 and source[1] == "msg" and source[2].isdigit() else None


async def _party_display_index(db: AsyncSession) -> dict[str, str]:
    """往来方格式键（正式名、全称、已确认别名）→ 主数据显示名（与销售列表同一显示名）；一个键对上多家的不认。"""

    index = await run_standard_read(db, lookup.party_name_ids)
    unique = {key: next(iter(ids)) for key, ids in index.items() if len(key) >= 2 and len(ids) == 1}
    labels = await logistics_policy().party_labels(db, set(unique.values())) if unique else {}
    return {key: labels[party_id] for key, party_id in unique.items() if labels.get(party_id)}


async def _party_display_names_for_raw(db: AsyncSession, raw_names: Iterable[Any]) -> dict[str, str]:
    """原文对方名 → 显示名（异常标题用）；解析不到的不进表，由调用处保留原文。"""

    cleaned = {_clean_summary_part(name) for name in raw_names} - {""}
    if not cleaned:
        return {}
    names = await _party_display_index(db)
    return {name: names[key] for name in cleaned if (key := normalize_master_text(name)) in names}


def _return_attribution_kind(attribution: dict[str, Any] | None) -> str | None:
    """ERPNext 运单归属栏记的是哪类归属（配置的回程或客户退货寄件人）。"""

    if not attribution:
        return None
    for rule in logistics_policy().receiving_attribution_rules:
        if attribution.get("source_type") == rule.source_type:
            return rule.source_type
    if attribution.get("source_type") == CUSTOMER_RETURN_ATTRIBUTION_SOURCE_TYPE or attribution.get("confidence") in {
        CUSTOMER_RETURN_ATTRIBUTION_CONFIDENCE, CUSTOMER_RETURN_ATTRIBUTION_PENDING_CONFIDENCE,
    }:
        return CUSTOMER_RETURN_ATTRIBUTION_SOURCE_TYPE
    return None


async def _load_shipment_business_rows(
    db: AsyncSession, erp: Any, docs: list[dict[str, Any]],
) -> dict[str, SimpleNamespace]:
    """配置的回程预览和更正入口使用的原单证据。"""

    rows: dict[str, SimpleNamespace] = {}
    for doc in docs:
        number = normalize_waybill(doc.get("awb_number"))
        if number and number not in rows:
            rows[number] = SimpleNamespace(shipment=erpnext_shipments.shipment_row(doc), doc=doc, documents={},
                                           subcontract=[], stock_events=[], return_case=None)
    if not rows:
        return {}
    wanted = sorted(rows)
    for number, doctype, row in await erpnext_shipments.formal_waybill_rows(erp, set(wanted), include_evidence=True):
        rows[number].documents.setdefault((doctype, row["name"]), row)
    for item in rows.values():
        for link in erpnext_shipments.links_for_display(item.doc):
            key = (link["doctype"], link["name"])
            if key not in item.documents:
                document = await erp.get(*key)
                if document.get("docstatus") == 1:
                    item.documents[key] = document
    for row in await logistics_policy().subcontract_rows(db, waybills=wanted):
        rows[row.waybill_no].subcontract.append(row)
    for event in await logistics_policy().stock_events(db, waybills=wanted):
        for number in event.waybills:
            if number in rows:
                rows[number].stock_events.append(event)
    for case in await return_writes.native_cases() or ():
        if case.waybill_no in rows:
            rows[case.waybill_no].return_case = case
    return rows


async def build_shipment_business_product_summaries(
    db: AsyncSession, erp: Any, docs: list[dict[str, Any]],
) -> dict[str, str]:
    """运单已有的业务说法（配置的回程预览、更正入口读数用）；没有任何业务证据的不进表。"""

    rows = await _load_shipment_business_rows(db, erp, docs)
    summaries: dict[str, str] = {}
    inbound_rule = _inventory_receiving_rule()
    for number, item in rows.items():
        if item.return_case is not None:
            summaries[number] = _sales_return_product_summary(item.return_case)
            continue
        parts: list[str] = []
        native_entries = set()
        for event in item.stock_events:
            if event.event_type != "inbound":
                _append_unique(parts, logistics_policy().terms.stock_summary)
            elif inbound_rule:
                _append_unique(parts, inbound_rule.business_summary)
            native_entries.update(event.stock_entries)
        for row in item.subcontract:
            _append_unique(parts, _subcontract_product_summary(row))
            native_entries.update(row.stock_entries)
            native_entries.add(row.id)
        for (doctype, name), row in item.documents.items():
            if doctype == "Delivery Note" and not row.get("is_return"):
                _append_unique(parts, f"销售发货 · {name}")
            elif name not in native_entries and row.get("subcontracting_order") not in native_entries:
                _append_unique(parts, f"{doctype} {name}")
        if parts:
            summaries[number] = "、".join(parts)
    return summaries


async def _shipment_business_report_rows(erp: Any) -> dict[str, dict[str, Any]]:
    """从 ERPNext 权威报表 Shipment Business 取运单业务种类、方向与对方（与物流页同一真相源）。"""
    call = getattr(erp, "call", None)
    if call is None:
        return {}
    report = await call(
        "frappe.desk.query_report.run",
        live=True,
        report_name="Shipment Business",
        filters={},
        ignore_prepared_report=1,
    ) or {}
    rows = report.get("result") if isinstance(report, dict) else None
    if not isinstance(rows, list):
        return {}
    return {str(item["name"]): item for item in rows if isinstance(item, dict) and item.get("name")}


async def build_shipment_business_fields(db: AsyncSession, erp: Any, docs: list[dict[str, Any]]) -> dict[str, dict[str, Any]]:
    """先守非业务标记，再复用 ERPNext Shipment Business 报表同步已关联正式单据的归属，无正式单据时回退承运方口径。"""
    if not docs:
        return {}
    rows = [erpnext_shipments.shipment_row(doc) for doc in docs]
    party_ids = {int((row.return_attribution or {}).get("party_id") or 0) for row in rows} - {0}
    parties = await logistics_policy().party_labels(db, party_ids) if party_ids else {}
    needs_report = any(not _shipment_marked_non_business(row) for row in rows)
    report_by_name = await _shipment_business_report_rows(erp) if needs_report else {}
    valid_directions = {SHIPMENT_DIRECTION_SENDING, SHIPMENT_DIRECTION_RECEIVING, SHIPMENT_DIRECTION_PENDING}
    fields = {}
    for doc, row in zip(docs, rows):
        attribution = _return_attribution_kind(row.return_attribution)
        rule = next((rule for rule in logistics_policy().receiving_attribution_rules
                     if rule.source_type == attribution), None)
        destination = row.receiver_address or (logistics_policy().external_route.address
                                               if row.source == SF_EXTERNAL_ROUTE_SOURCE else "")
        direction = classify_shipment_direction(destination)
        party = ""
        if _shipment_marked_non_business(row):
            # 人工明确标为私人/非业务的运单绝不被后续业务单据覆盖。
            kind = SHIPMENT_BUSINESS_KIND_PRIVATE
        else:
            report_row = report_by_name.get(str(doc.get("name") or ""))
            report_kind = _clean_summary_part((report_row or {}).get("business_kind"))
            if report_kind and report_kind not in (SHIPMENT_BUSINESS_KIND_OTHER, SHIPMENT_BUSINESS_KIND_PRIVATE):
                kind = report_kind
                report_direction = _clean_summary_part(report_row.get("direction"))
                if report_direction in valid_directions:
                    direction = report_direction
                party = _clean_summary_part(report_row.get("counterparty_name"))
            elif rule:
                kind, direction, party = rule.business_kind, SHIPMENT_DIRECTION_RECEIVING, rule.display_party_fallback
            elif attribution == CUSTOMER_RETURN_ATTRIBUTION_SOURCE_TYPE:
                kind, direction = SHIPMENT_BUSINESS_KIND_CUSTOMER_RETURN, SHIPMENT_DIRECTION_RECEIVING
                party = parties.get(int(row.return_attribution.get("party_id") or 0), "")
            else:
                kind = SHIPMENT_BUSINESS_KIND_OTHER
                party = {SHIPMENT_DIRECTION_RECEIVING: row.sender_name,
                         SHIPMENT_DIRECTION_SENDING: row.receiver_name}.get(direction) or ""
        fields[normalize_waybill(row.waybill_no)] = {"business_kind": kind, "direction": direction, "counterparty_name": party}
    return fields


async def classify_unattributed_erpnext_shipments(
    db: AsyncSession,
    erp: Any,
    *,
    waybill_nos: Iterable[str] | None = None,
    include_other: bool = False,
) -> dict[str, int]:
    """同步未归属（空或 other）运单的静态快照：已标 private/非业务绝不覆盖，其余与 Shipment Business 报表对齐。"""
    docs_by_name: dict[str, dict[str, Any]] = {}
    if waybill_nos is None:
        for doc in await erpnext_shipments.list_shipments(erp, filters=[["carrier", "=", "sf"]], live=True):
            docs_by_name[doc["name"]] = doc
    else:
        for doc in await erpnext_shipments.list_shipments(
            erp, waybills=sorted(set(waybill_nos)), filters=[["carrier", "=", "sf"]], live=True,
        ):
            docs_by_name[doc["name"]] = doc
        if include_other:
            # 运单先于发货单入账时快照落成 other；同步时一并复查历史滞留 other 的顺丰运单，避免滚出页面后无法自愈。
            for doc in await erpnext_shipments.list_shipments(
                erp,
                filters=[["carrier", "=", "sf"], [erpnext_shipments.DETAIL_FIELD, "like", f'%"{SHIPMENT_BUSINESS_KIND_OTHER}"%']],
                live=True,
            ):
                docs_by_name.setdefault(doc["name"], doc)
    pending = [
        doc for doc in docs_by_name.values()
        if json.loads(doc.get(erpnext_shipments.DETAIL_FIELD) or "{}").get("business_kind")
        in (None, "", SHIPMENT_BUSINESS_KIND_OTHER)
    ]
    fields = await build_shipment_business_fields(db, erp, pending)
    changed = 0
    for doc in pending:
        detail = json.loads(doc.get(erpnext_shipments.DETAIL_FIELD) or "{}")
        updated = {**detail, **fields[normalize_waybill(doc["awb_number"])]}
        if updated != detail:
            full = await erp.get(erpnext_shipments.DOCTYPE, doc["name"], live=True)
            if full["modified"] != doc["modified"]:
                raise RuntimeError("运单已变化，请重新同步")
            _, did = await erpnext_shipments.save_and_readback(erp, full, {
                erpnext_shipments.DETAIL_FIELD: json.dumps(updated, ensure_ascii=False, default=str, sort_keys=True),
            })
            changed += int(did)
    return {"considered": len(pending), "classified": changed}


def _message_time(message: SourceMessage) -> datetime:
    return message.occurred_at


def _message_waybill_text(message: SourceMessage) -> str:
    """Read the message and its parsed facts, leaving out lookup and replay context."""
    context_fields = {
        "formal_context",
        "linked_formal_record",
        "prior_context",
        "_previous_parse_state",
        "reprocess_audit",
    }
    try:
        facts = json.loads(
            message.parsed_data_json or "null",
            object_hook=lambda payload: {
                key: value for key, value in payload.items() if key not in context_fields
            },
        )
    except json.JSONDecodeError:
        facts = None
    if isinstance(facts, dict) and isinstance(command := facts.get("editable_owner_command"), dict):
        facts = command.get("payload")
    parsed_text = json.dumps(facts, ensure_ascii=False) if facts else ""
    return "\n".join(part for part in (message.content, parsed_text) if part)


async def _shipping_group_messages_since(
    start: datetime,
    *,
    states: Any = None,
) -> list[SourceMessage]:
    """销售发货群 start 之后的群消息：消息时间在 start 之后，或没有消息时间而采集时刻在 start 之后；按消息号排。"""

    # start 是业务时间（北京时间）；采集时刻是世界时，按消息口口径先换（#3880）。
    timed = await message_store.list_messages(groups=[logistics_policy().sales_shipping_group], states=states, since=start)
    untimed = await message_store.list_messages(groups=[logistics_policy().sales_shipping_group], states=states,
                                                collected_since=utc_time(start))
    found = {int(row.id): row for row in timed}
    for row in untimed:
        if row.wechat_timestamp is None and row.occurred_at is not None and row.occurred_at >= start:
            found.setdefault(int(row.id), row)
    return [found[number] for number in sorted(found)]


async def _wechat_waybill_index(
    db: AsyncSession,
    *,
    start: datetime,
) -> dict[str, list[dict[str, Any]]]:
    rows = [
        row
        for row in await _shipping_group_messages_since(start)
        if row.parse_status not in IGNORED_WAYBILL_PARSE_STATUSES
    ]
    index: dict[str, list[dict[str, Any]]] = {}
    for row in rows:
        for mention in _message_waybill_mentions(row):
            waybill_no = mention.pop("waybill_no")
            index.setdefault(waybill_no, []).append(mention)
    return index


def _message_waybill_mentions(row: SourceMessage) -> list[dict[str, Any]]:
    return [
        {
            "waybill_no": waybill_no,
            "message_id": row.id,
            "group_name": row.group_name,
            "message_time": _message_time(row),
            "parsed_type": row.parsed_type,
            "parse_status": row.parse_status,
        }
        for waybill_no in extract_waybill_numbers(_message_waybill_text(row))
    ]


def _business_date_time(value: Any) -> datetime | None:
    if isinstance(value, datetime):
        return value.replace(tzinfo=None)
    if isinstance(value, date_type):
        return datetime.combine(value, time_type(hour=12))
    return None


async def _customer_return_sender_party(
    db: AsyncSession,
    *,
    sender_name: str | None,
) -> tuple[Any, str | None, str | None]:
    """寄件人名经主数据统一解析器闭合到唯一在用往来方（联系人可用），返回（解析结论, 认法, 没认上的原因）。

    0 个或多个不同往来方时不归属。解析结论带往来方编号、正式名和全部角色。
    """

    resolution = await logistics_policy().resolve_party(
        db, "party", sender_name, context={"allow_contact": True}
    )
    if resolution.status == "ambiguous":
        return None, None, "ambiguous_party"
    if resolution.entity_id is None or resolution.status not in {
        "resolved",
        "role_missing",
    }:
        return None, None, "no_unique_party"
    matched_by = {
        "confirmed_alias": "alias",
        "canonical_name": "canonical",
    }.get(resolution.method, resolution.method)
    return resolution, "contact" if resolution.contact_id else matched_by, None


def _inventory_receiving_rule():
    return next((rule for rule in logistics_policy().receiving_attribution_rules
                 if rule.evidence_party_role == logistics_policy().stock_party_role), None)


async def _receiving_history_shipments(db, role):
    formal_names = set(await logistics_policy().party_names_for_role(db, role))
    if not formal_names:
        return []
    waybills = {
        waybill for event in await logistics_policy().stock_events(db)
        if event.event_type == "inbound" and event.customer_name in formal_names for waybill in event.waybills
    }
    erp = ErpClient.from_settings()
    waybills.update(
        number for number, doctype, row in await erpnext_shipments.formal_waybill_rows(erp, include_evidence=True)
        if doctype == "Stock Entry" and not row.get("subcontracting_order") and row.get("supplier") in formal_names
    )
    if not waybills:
        return []
    return await _receiving_import_shipments(sorted(waybills), erp=erp)


async def _receiving_import_shipments(numbers, *, erp=None):
    docs = await erpnext_shipments.list_shipments(
        erp or ErpClient.from_settings(), waybills=numbers, filters=[["carrier", "=", "sf"]])
    return [erpnext_shipments.shipment_row(doc) for doc in docs]


async def _receiving_inbound_events(db, role):
    names = set(await logistics_policy().party_names_for_role(db, role))
    if not names:
        return []
    return [event for event in await logistics_policy().stock_events(db)
            if event.event_type == "inbound" and event.customer_name in names]


async def receiving_shipment(db: AsyncSession, shipment_id: int | str | None = None, *, waybill_no: str | None = None):
    """配置的回程件按运单读这一票，返回（运单行, ERPNext 运单原文），找不到回（None, None）。

    shipment_id 是 ERPNext 运单单据名（老表整数号经搬迁来源键也认得），更正入口按顺丰运单号找。"""

    erp = ErpClient.from_settings()
    if waybill_no is not None:
        rows = await erpnext_shipments.list_shipments(
            erp, waybills=[waybill_no], filters=[["carrier", "=", "sf"]])
        doc = await erp.get(erpnext_shipments.DOCTYPE, rows[0]["name"]) if len(rows) == 1 else None
    else:
        doc = await erpnext_shipments.shipment_by_ref(erp, shipment_id)
    return (erpnext_shipments.shipment_row(doc), doc) if doc else (None, None)


async def receiving_business_summary(db: AsyncSession, waybill_no: str, doc: dict[str, Any] | None) -> str | None:
    """一票收件已有的业务归属说法（配置的回程预览、更正入口读数共用）。

    配置的回程和退货件的归属记在 ERPNext 运单的归属栏；业务单据上记的运单（库存回库凭证、外协、发货单、收货单）、
    运单自己的业务挂接和退货案由统一的业务证据读；个人件标记也在那张运单上。"""

    if doc is None:
        return None
    row = erpnext_shipments.shipment_row(doc)
    summary = ((await build_shipment_business_product_summaries(db, ErpClient.from_settings(), [doc])).get(waybill_no)
               or (row.return_attribution or {}).get("product_summary"))
    if summary:
        return summary
    if _shipment_marked_non_business(row):
        return "个人/非公司业务"
    return None


def receiving_owner() -> ReceivingAttribution:
    return ReceivingAttribution(
        require_enabled=require_logistics_module_enabled, shipment=receiving_shipment,
        summary=receiving_business_summary, direction=classify_shipment_direction,
        import_shipments=_receiving_import_shipments, history_shipments=_receiving_history_shipments,
        inbound_events=_receiving_inbound_events, waybill_events=logistics_policy().stock_events,
        latest_outbound=logistics_policy().latest_outbound, record_attribution=erpnext_shipments.record_return_attribution,
    )


async def sync_customer_return_sender_attributions(
    db: AsyncSession,
    *,
    waybill_nos: list[str],
) -> dict[str, Any]:
    """寄件人命中客户正式联系人时，把收货件归属为客户退货。

    customer 角色 only；processor/supplier（加工/委外
    外发回件）不是退货，一律跳过。已有任意链接的运单不重复处理，后续正式
    同号运单链接可覆盖本归属。
    """

    require_logistics_module_enabled()
    clean_waybills = sorted(
        {
            normalize_waybill(value)
            for value in waybill_nos
            if normalize_waybill(value)
        }
    )
    erp = ErpClient.from_settings()
    docs = await erpnext_shipments.list_shipments(erp, waybills=clean_waybills, filters=[["carrier", "=", "sf"]])
    shipments = [erpnext_shipments.shipment_row(doc) for doc in docs]
    linked_waybills = set(await erpnext_shipments.formal_waybill_documents(erp, clean_waybills))
    linked_waybills.update(await load_sales_return_case_bound_waybills(db, clean_waybills))
    linked_waybills.update(row.waybill_no for row in shipments if row.return_attribution)
    for shipment in shipments:
        if shipment.waybill_no not in linked_waybills:
            doc = await erp.get(erpnext_shipments.DOCTYPE, shipment.id)
            if erpnext_shipments.links_for_display(doc):
                linked_waybills.add(shipment.waybill_no)
    counts: dict[str, Any] = {
        "considered": len(shipments),
        "applied": 0,
        "pending_applied": 0,
        "duplicate": 0,
        "no_unique_party": 0,
        "ambiguous_party": 0,
        "not_customer_role": 0,
        "ambiguous_return": 0,
        "waybills": [],
    }
    for shipment in shipments:
        if (
            _shipment_is_cancelled(shipment)
            or _shipment_marked_non_business(shipment)
            or classify_shipment_direction(shipment.receiver_address)
            != SHIPMENT_DIRECTION_RECEIVING
        ):
            continue
        if shipment.waybill_no in linked_waybills:
            counts["duplicate"] += 1
            continue
        party, matched_by, miss_reason = await _customer_return_sender_party(
            db,
            sender_name=shipment.sender_name,
        )
        if miss_reason is not None:
            counts[miss_reason] += 1
            continue
        assert party is not None and matched_by is not None
        party_id, party_label = int(party.entity_id), _clean_summary_part(party.label)
        role_keys = set(party.roles)
        # customer 角色 only：processor/supplier 寄回的是外发加工回件，不是退货。
        if "customer" not in role_keys or role_keys & {"processor", "supplier"}:
            counts["not_customer_role"] += 1
            continue
        anchor = _shipment_anchor_time(shipment)
        if anchor is None:
            # created_at 恒有默认值，仅防御无时间锚的历史行。
            continue
        window_days = timedelta(
            days=owner_threshold("logistics", "customer_return_attribution_window_days")
        )
        window_start = anchor.date() - window_days
        window_end = (shipment.signed_time or anchor).date() + window_days
        party_name_keys = {normalize_master_text(party_label), *await run_standard_read(db, lambda conn: lookup.party_name_ids(conn, party_ids=[party_id]))}
        # 窗口内这家客户的毛坯退回：ERPNext 退货发货单（客户名按往来方正式名、全称和已确认别名认）。
        matched = sorted(
            (line for line in await logistics_policy().return_deliveries(start=window_start, end=window_end)
             if normalize_master_text(line.get("customer_name")) in party_name_keys
             or normalize_master_text(line.get("customer")) in party_name_keys),
            key=lambda line: (line["date"], line["name"], line.get(logistics_policy().terms.return_item_identifier) or ""),
        )
        return_notes = sorted({line["name"] for line in matched})
        evidence = {"party_id": party_id, "matched_by": matched_by}

        async def record_pending(details):
            await erpnext_shipments.record_return_attribution(
                erp, shipment.id, {**details, "confidence": CUSTOMER_RETURN_ATTRIBUTION_PENDING_CONFIDENCE},
            )

        if len(return_notes) > 1:
            # 同窗口内该客户有多张退货发货单（live 2026-09-17 同一客户：
            # 273g/L10-63 同期）：归属到客户是确定的，只是对不上具体哪一张；
            # 记待人工对应，不再追问"这是谁的件"。
            counts["ambiguous_return"] += 1
            ambiguous_parts = [
                f"退货件：{party_label}",
                "多笔退货待人工对应",
            ]
            cargo_label = _clean_summary_part(shipment.cargo_name)
            if cargo_label:
                ambiguous_parts.append(cargo_label)
            await record_pending({
                **evidence, "candidate_delivery_notes": return_notes,
                "product_summary": " · ".join(ambiguous_parts),
            })
            counts["waybills"].append(shipment.waybill_no)
            continue
        if return_notes:
            first = matched[0]
            summary_parts = [f"退货：{party_label}"]
            item_label = _clean_summary_part(first.get(logistics_policy().terms.return_item_identifier))
            if item_label:
                summary_parts.append(item_label)
            await erpnext_shipments.record_return_attribution(erp, shipment.id, {
                **evidence, "product_summary": " · ".join(summary_parts),
                "confidence": CUSTOMER_RETURN_ATTRIBUTION_CONFIDENCE, "delivery_note": return_notes[0],
                "source_date": first["date"],
            })
            counts["applied"] += 1
            counts["waybills"].append(shipment.waybill_no)
            continue
        # 窗口内还没有退货登记：记待登记，
        # 让异常先归属到客户并标明"待登记"，不再追问寄件人。
        pending_parts = [f"退货件待登记：{party_label}"]
        cargo_label = _clean_summary_part(shipment.cargo_name)
        if cargo_label:
            pending_parts.append(cargo_label)
        await record_pending({**evidence, "product_summary": " · ".join(pending_parts)})
        counts["pending_applied"] += 1
        counts["waybills"].append(shipment.waybill_no)
    return counts


def _business_waybill_text(*parts: Any) -> str:
    values: list[str] = []
    for part in parts:
        if part is None:
            continue
        text = str(part).strip()
        if text:
            values.append(text)
    return "\n".join(values)


def _no_waybill_comment() -> str:
    return logistics_policy().no_waybill.owner_confirmation_comment


def _customer_is_waybill_exempt(customer: Any) -> bool:
    exempt = logistics_policy().no_waybill.exempt_customers
    if not exempt:
        return False
    target = normalize_master_text(str(customer or ""))
    if not target:
        return False
    return any(normalize_master_text(name) == target for name in exempt if str(name or "").strip())


def _business_no_sf_required(text: str) -> bool:
    markers = logistics_policy().no_waybill.text_markers
    if not markers:
        return False
    plain = unescape(re.sub(r"<[^>]+>", "\n", str(text or "")))
    tokens = re.sub(r"\s*=\s*", "=", plain.lower())
    return any(re.search(rf"(?<![a-z0-9_]){re.escape(marker)}(?![a-z0-9_])", tokens) for marker in markers)


def _business_row_requires_no_waybill(row: Any, *, legacy_text: str) -> bool:
    requirement = str(getattr(row, "logistics_requirement", None) or "unknown")
    if requirement in {"no_sf", "other_carrier", "pickup"}:
        return True
    if requirement == "sf_required":
        return False
    return _business_no_sf_required(legacy_text)


def _stock_requires_no_waybill(row: Any, *, legacy_text: str) -> bool:
    return bool(canonical_waybill(row.tracking_no)
                or row.needs_no_waybill
                or _business_no_sf_required(legacy_text))


def _stock_business_waybill_text(row: Any) -> str:
    return _business_waybill_text(row.carrier, f"tracking_no: {row.tracking_no or ''}", row.item_summary, row.notes)


def _non_business_markers_from_text(text: str) -> list[str]:
    normalized = str(text or "").lower().replace(" ", "")
    return [marker for marker in NON_BUSINESS_SHIPMENT_MARKERS if marker in normalized]


def _shipment_marked_non_business(shipment: SimpleNamespace) -> bool:
    text = _business_waybill_text(
        shipment.route_remark,
        shipment.customer_order_no,
        shipment.raw_summary_json,
    )
    return bool(_non_business_markers_from_text(text))


def _normalize_non_business_scope(scope: str | None) -> str:
    value = str(scope or "personal").strip().lower()
    return value if value in NON_BUSINESS_SHIPMENT_SCOPES else "personal"


def _shipment_marker_identity(token: str) -> tuple[str, str] | None:
    key, separator, value = token.strip().partition("=")
    if not separator:
        return None
    key = key.strip().casefold()
    value = value.strip()
    if f"{key}=" in MANUAL_DELIVERED_MARKER_PREFIXES:
        # 操作者值不是语法，不压缩内部空白或改变大小写。
        return key, value.casefold() if key in {"manual_delivered", "manual_delivered_revoked"} else value
    normalized = f"{key}={value.casefold()}"
    if normalized in NON_BUSINESS_SHIPMENT_MARKERS:
        return key, value.casefold()
    return None


def _deduplicate_shipment_markers(text: str) -> str:
    seen: set[tuple[str, str]] = set()
    parts = re.split(r"([；;])", text)
    for index in range(len(parts) - 1, -1, -2):
        identity = _shipment_marker_identity(parts[index])
        if identity is None:
            continue
        if identity in seen:
            parts[index] = ""
            if index > 0:
                parts[index - 1] = ""
        else:
            seen.add(identity)
    return "".join(parts).strip("；; ")


def _manual_delivered_marker_tokens(
    text: str | None,
    *,
    prefixes: tuple[str, ...] = MANUAL_DELIVERED_MARKER_PREFIXES,
) -> list[str]:
    parts = re.split(r"[；;]", str(text or ""))
    return [part.strip() for part in parts if (
        _shipment_marker_identity(part) is not None
        and f"{_shipment_marker_identity(part)[0]}=" in prefixes
    )]


def _strip_manual_delivered_tokens(text: str | None, *, prefixes: tuple[str, ...]) -> str:
    parts = re.split(r"([；;])", str(text or ""))
    kept: list[str] = []
    for part in parts:
        if part in {"；", ";"}:
            kept.append(part)
        elif (part.strip().partition("=")[0].strip().casefold() + "=") in prefixes:
            continue
        else:
            kept.append(part)
    stripped = "".join(kept).strip("；; ")
    return re.sub(r"[；;]\s*[；;]", "；", stripped)


def resolve_manual_delivered_infos(shipments) -> dict[str, dict[str, Any] | None]:
    """运单当前人工确认收到的事实（记在 ERPNext 运单的人工签收栏），供输出与提醒口径共用。"""

    return {row.id: row.manual_info for row in shipments}


def _manual_delivered_state(info: dict[str, Any] | None) -> dict[str, Any]:
    return {
        "manual_delivered": info is not None,
        "delivered_at": (info or {}).get("delivered_at"),
        "confirmed_by": (info or {}).get("confirmed_by"),
        "reason": (info or {}).get("reason"),
    }


def _clean_manual_delivered_field(value: str | None, *, default: str) -> str:
    # 分号是标记分隔符，值里出现会被拆开，直接去掉。
    text = re.sub(r"[；;]", " ", str(value or "")).strip()
    return (text or default)[:120]


def _parse_manual_delivered_date(value: str | None) -> str:
    text = str(value or "").strip()
    if not text:
        return _logistics_business_now().date().isoformat()
    try:
        return datetime.strptime(text, "%Y-%m-%d").date().isoformat()
    except ValueError as exc:
        raise ValueError("delivered_date_invalid") from exc


async def mark_logistics_shipment_non_business(
    db: AsyncSession,
    *,
    shipment_id: int | str,
    scope: str = "personal",
    reason: str | None = None,
) -> dict[str, Any] | None:
    require_logistics_module_enabled()
    erp = ErpClient.from_settings()
    doc = await erpnext_shipments.shipment_by_ref(erp, shipment_id)
    if doc is None:
        return None
    row = erpnext_shipments.shipment_row(doc)
    result = _mark_shipment_non_business(row, scope=scope, reason=reason)
    values: dict[str, Any] = {"bizhub_logistics_remark": row.route_remark} if result["changed"] else {}
    detail = json.loads(doc.get(erpnext_shipments.DETAIL_FIELD) or "{}")
    updated_detail = {**detail, "business_kind": SHIPMENT_BUSINESS_KIND_PRIVATE, "counterparty_name": ""}
    if updated_detail != detail:
        values[erpnext_shipments.DETAIL_FIELD] = json.dumps(updated_detail, ensure_ascii=False, default=str, sort_keys=True)
    current, _ = await erpnext_shipments.save_and_readback(erp, doc, values)
    return {**result, "shipment": erpnext_shipments.shipment_row(current)}


def _mark_shipment_non_business(shipment, *, scope, reason):
    clean_scope = _normalize_non_business_scope(scope)
    direction = shipment_direction_label(classify_shipment_direction(shipment.receiver_address))
    clean_reason = str(reason or "").strip()
    if not clean_reason:
        clean_reason = f"用户确认：私人{direction}，非销售/公司业务{direction}"

    markers = [NON_BUSINESS_SHIPMENT_PRIMARY_MARKER, f"shipment_scope={clean_scope}"]
    previous_remark = str(shipment.route_remark or "").strip()
    route_remark = _strip_manual_delivered_tokens(
        previous_remark, prefixes=("shipment_scope=",)
    )
    normalized_route_remark = route_remark.lower().replace(" ", "")
    missing_markers = [
        marker for marker in markers if marker not in normalized_route_remark
    ]
    changed = False
    if missing_markers:
        additions = []
        if clean_reason and clean_reason not in route_remark:
            additions.append(clean_reason)
        additions.extend(missing_markers)
        marker_text = "；".join(additions)
        new_remark = f"{route_remark}；{marker_text}" if route_remark else marker_text
        changed = new_remark != previous_remark
        if changed:
            shipment.route_remark = new_remark
            shipment.updated_at = utc_now()

    return {
        "shipment": shipment,
        "changed": changed,
        "markers": markers,
        "route_remark": shipment.route_remark,
    }


async def confirm_logistics_shipment_delivered(
    db: AsyncSession,
    *,
    shipment_id: int | str,
    delivered_date: str | None = None,
    note: str | None = None,
    confirmed_by: str = "admin",
) -> dict[str, Any] | None:
    """人工确认已收到（正式 Owner 动作，不写顺丰同步栏）。

    记进 ERPNext 运单的人工签收栏（含前值、原因、操作者与操作时间）；顺丰后来给出真实签收时，
    展示以顺丰为准，人工记录继续保留。
    """

    require_logistics_module_enabled()
    return await erpnext_shipments.manual_delivery(
        ErpClient.from_settings(), shipment_id, action="confirm",
        actor=_clean_manual_delivered_field(confirmed_by, default="admin"),
        reason=str(note or "").strip() or "用户确认已收到",
        delivered_at=_parse_manual_delivered_date(delivered_date),
    )


async def revoke_logistics_shipment_delivered(
    db: AsyncSession,
    *,
    shipment_id: int | str,
    revoked_by: str = "admin",
    reason: str | None = None,
) -> dict[str, Any] | None:
    """撤销人工确认：ERPNext 运单的人工签收栏记下撤销，原确认留在前值里。"""

    require_logistics_module_enabled()
    return await erpnext_shipments.manual_delivery(
        ErpClient.from_settings(), shipment_id, action="revoke",
        actor=_clean_manual_delivered_field(revoked_by, default="admin"),
        reason=str(reason or "").strip(),
    )


def _stock_event_waybill_rows(events, formal_rows):
    """库存外发事件上的运单，按库存凭证的正式来源行并进业务索引。

    读单入账把运单号记在凭证说明里，凭证运单栏只在事后补录时才有；只读运单栏会漏掉外发件，
    到付外发就既不报“外部路由待补”也不会被主动查询。凭证运单栏已记的同号同凭证不重复。"""

    seen = {(number, row["name"]) for number, doctype, row in formal_rows if doctype == "Stock Entry"}
    rows = []
    for event in events:
        if event.event_type == "inbound" or event.needs_no_waybill or not event.stock_entries:
            continue
        name = event.stock_entries[0]
        for number in event.waybills:
            if not any((number, entry) in seen for entry in event.stock_entries):
                rows.append((number, "Stock Entry", {
                    "name": name, "bizhub_source": event.source_label,
                    "supplier": event.customer_name, "posting_date": event.event_date,
                }))
    return rows


def _formal_match_index(rows):
    index = defaultdict(list)
    for number, doctype, row in rows:
        source = row.get("bizhub_source") or ""
        if doctype == "Delivery Note":
            parsed, kind, label = "sales_batch", "sales_order", "销售发货"
            evidence = {"delivery_note": row["name"], "customer_name": row.get("customer_name") or row.get("customer")}
        elif order := row.get("subcontracting_order"):
            parsed, kind, label = logistics_policy().terms.subcontract_parsed, logistics_policy().terms.subcontract_source, "委外订单"
            evidence = {"subcontracting_order": order, "vendor_name": row.get("supplier"),
                        "stock_entries": [row["name"]]}
        elif source.startswith(logistics_policy().terms.stock_prefixes):
            parsed, kind, label = source.partition(":")[0], logistics_policy().terms.stock_source, logistics_policy().terms.stock_document_label
            evidence = {"stock_entries": [row["name"]], "customer_name": row.get("supplier")}
        else:
            parsed, kind, label = doctype, doctype, doctype
            evidence = {"doctype": doctype, "name": row["name"]}
        moment = _parse_datetime(" ".join(str(row[field]) for field in ("posting_date", "posting_time")
                                         if row.get(field)))
        index[number].append({
            "message_id": _native_logistics_source_message(source), "group_name": logistics_policy().sales_shipping_group,
            "message_time": moment, "parsed_type": parsed, "parse_status": "formal_business",
            "source_type": kind, "source_label": label, "evidence": evidence,
        })
    return index


def _business_missing_waybill_anomaly(
    *,
    source_type: str,
    source_label: str,
    business_time: datetime | None,
    source_message_id: int | None,
    related_path: str,
    evidence: dict[str, Any],
    subject_head: str = "",
    goods_summary: str = "",
) -> dict[str, Any]:
    # 标题按 #877 readable_subject_label 口径带上业务主体（日期 + 对方），
    # 原因一句话带货物摘要，让人不看详情也能分清是哪一单。
    label = f"{subject_head}{source_label}缺快递单号" if subject_head else f"{source_label}缺快递单号"
    if goods_summary:
        detail = f"{goods_summary}已发货，但记录文本和明确物流关联里都没有顺丰单号；需要从原图或办公室发货单补录。"
    else:
        detail = "正式业务记录已发货，但记录文本和明确物流关联里都没有顺丰单号；需要从原图或办公室发货单补录。"
    source_id = next(
        (
            evidence.get(key)
            for key in (
                "sales_order_id",
                "delivery_note",
                "procurement_id",
                "subcontracting_order",
                logistics_policy().terms.stock_event_key,
            )
            if evidence.get(key) is not None
        ),
        None,
    )
    return {
        "type": BUSINESS_SHIPMENT_MISSING_WAYBILL,
        "severity": "warning",
        "label": label,
        "detail": detail,
        "waybill_no": "",
        "carrier": "business",
        "business_time": business_time,
        "shipment_id": None,
        "sales_order_id": evidence.get("sales_order_id"),
        "procurement_id": evidence.get("procurement_id"),
        "event_id": evidence.get("subcontracting_order") or evidence.get(logistics_policy().terms.stock_event_key),
        "row_key": f"{source_type}:{source_id}" if source_id is not None else None,
        "source_message_id": source_message_id,
        "related_path": related_path,
        "evidence": {
            "source_type": source_type,
            "source_label": source_label,
            **evidence,
        },
    }


def _missing_waybill_subject_head(
    business_time: datetime | None,
    party_name: Any,
    display_names: dict[str, str],
) -> str:
    """标题主体头：“日期＋对方”；显示名解析不到保留原文。"""

    date_text = (
        f"{business_time.month}/{business_time.day}" if isinstance(business_time, datetime) else ""
    )
    raw = _clean_summary_part(party_name)
    party = display_names.get(raw) or raw
    return " ".join(part for part in (date_text, party) if part)


def _subcontract_missing_waybill_goods(row: Any) -> str:
    return " ".join(
        part
        for part in (
            _clean_summary_part(getattr(row, logistics_policy().terms.subcontract_product_field)),
            _clean_summary_part(row.spec),
            f"{row.sent_quantity}{logistics_policy().terms.subcontract_unit}" if row.sent_quantity is not None else "",
        )
        if part
    )


async def _business_missing_waybill_anomalies(
    db: AsyncSession,
    *,
    start: datetime,
    now: datetime,
) -> list[dict[str, Any]]:
    start_date = start.date()
    anomalies: list[dict[str, Any]] = []
    notes = await _sales_logistics_notes()

    subcontract_rows = [row for row in await logistics_policy().subcontract_rows(db, include_untracked=True)
                    if row.stock_entry and not row.waybill_no and row.sent_date >= start_date]
    stock_rows = [row for row in await logistics_policy().stock_events(db, outbound_only=True)
                     if row.event_type == "outbound_processing"
                     and (event_time := _business_date_time(row.event_date)) is not None
                     and event_time.date() >= start_date]
    # 标题对方显示名一次解析：三类来源共用主体主数据 confirmed 别名折叠。
    display_names = await _party_display_names_for_raw(
        db,
        [
            *(note.get("customer_name") or note["customer"] for note in notes),
            *(row.vendor_name for row in subcontract_rows),
            *(row.customer_name for row in stock_rows),
        ],
    )

    from backend.modules.sales_settlement.public import delivery_note_shipped_at

    notes = [note for note in notes if not _document_waybill_check("Delivery Note", note)
             and (time := delivery_note_shipped_at(note)) >= start and _waybill_missing_is_due(time, now=now)]
    links = {
        "Delivery Note": [note["name"] for note in notes],
        "Subcontracting Order": [row.id for row in subcontract_rows],
        "Stock Entry": [name for row in stock_rows for name in row.stock_entries],
    }
    erp = ErpClient.from_settings()
    try:
        confirmed = {doctype: await _owner_confirmed_waybills(erp, doctype, names) for doctype, names in links.items() if names}
    finally:
        await erp.close()

    for note in notes:
        if note["name"] in confirmed.get("Delivery Note", ()):
            continue
        business_time = delivery_note_shipped_at(note)
        customer = note.get("customer_name") or note["customer"]
        anomalies.append(_business_missing_waybill_anomaly(
            source_type="sales_order",
            source_label="销售发货",
            business_time=business_time,
            source_message_id=_native_logistics_source_message(note.get("bizhub_source")),
            related_path="/sales",
            subject_head=_missing_waybill_subject_head(business_time, customer, display_names),
            evidence={"delivery_note": note["name"], "customer_name": customer},
        ))

    for row in subcontract_rows:
        business_time = _business_date_time(row.sent_date)
        if isinstance(business_time, datetime) and business_time < start:
            continue
        if not _waybill_missing_is_due(business_time, now=now):
            continue
        if (_business_row_requires_no_waybill(row, legacy_text=_business_waybill_text(row.notes))
                or row.id in confirmed.get("Subcontracting Order", ())):
            continue
        anomalies.append(
            _business_missing_waybill_anomaly(
                source_type=logistics_policy().terms.subcontract_source,
                source_label=logistics_policy().terms.subcontract_label,
                business_time=business_time,
                source_message_id=_native_logistics_source_message(row.source),
                related_path="/processing",
                subject_head=_missing_waybill_subject_head(
                    business_time, row.vendor_name, display_names
                ),
                goods_summary=_subcontract_missing_waybill_goods(row),
                evidence={
                    "subcontracting_order": row.id,
                    "waybill_reference": ("Subcontracting Order", row.id),
                    "vendor_name": row.vendor_name,
                    logistics_policy().terms.subcontract_product_field: getattr(row, logistics_policy().terms.subcontract_product_field),
                    "spec": row.spec,
                    "sent_quantity": row.sent_quantity,
                    "sent_date": row.sent_date.isoformat() if row.sent_date else None,
                },
            )
        )

    for row in stock_rows:
        business_time = _business_date_time(row.event_date) or row.created_at
        if isinstance(business_time, datetime) and business_time < start:
            continue
        if not _waybill_missing_is_due(business_time, now=now):
            continue
        if (_stock_requires_no_waybill(row, legacy_text=_stock_business_waybill_text(row))
                or (row.stock_entries and set(row.stock_entries) <= confirmed.get("Stock Entry", set()))):
            continue
        anomalies.append(
            _business_missing_waybill_anomaly(
                source_type=logistics_policy().terms.stock_source,
                source_label=logistics_policy().terms.stock_label,
                business_time=business_time,
                source_message_id=row.context_message_id or row.source_image_id,
                related_path="/inventory",
                subject_head=_missing_waybill_subject_head(
                    business_time, row.customer_name, display_names
                ),
                goods_summary=_clean_summary_part(row.item_summary),
                evidence={
                    logistics_policy().terms.stock_event_key: row.id,
                    "waybill_reference": ("Stock Entry", row.stock_entries[0]) if len(row.stock_entries) == 1 else None,
                    "customer_name": row.customer_name,
                    "item_summary": row.item_summary,
                },
            )
        )
    return anomalies


def _shipment_anchor_time(row: SimpleNamespace) -> datetime | None:
    return row.order_time or row.pickup_time or row.latest_event_time or row.created_at


def _shipment_is_cancelled(row: SimpleNamespace) -> bool:
    """Treat the carrier's explicit terminal cancellation as inactive history.

    The shipment row and raw SF evidence remain intact.  If SF later publishes
    a non-cancelled status, the normal projection becomes active again.
    """

    return str(row.status_text or "").strip() in CANCELLED_SHIPMENT_STATUS_TEXTS


def _sending_attribution_due_at(row: SimpleNamespace) -> datetime | None:
    """Give a newly-created SF order time to meet its sales-group evidence."""

    order_time = _as_business_naive_datetime(row.order_time)
    return (
        order_time
        + timedelta(
            hours=owner_threshold("logistics", "sf_sending_attribution_grace_hours")
        )
        if order_time
        else None
    )


def _sending_attribution_is_due(row: SimpleNamespace, *, now: datetime) -> bool:
    due_at = _sending_attribution_due_at(row)
    return due_at is None or now >= due_at


def _sending_attribution_grace_evidence(
    row: SimpleNamespace,
    *,
    now: datetime,
) -> dict[str, Any]:
    due_at = _sending_attribution_due_at(row)
    evidence: dict[str, Any] = {
        "attribution_grace_policy": SF_SENDING_ATTRIBUTION_GRACE_POLICY,
    }
    if due_at is not None:
        evidence["attribution_due_at"] = due_at.isoformat(timespec="seconds")
        evidence["attribution_due"] = now >= due_at
    return evidence


async def _sales_source_in_flight_times(db: AsyncSession, *, start: datetime) -> list[datetime]:
    """销售发货群里还没办完的来源的时间（见 ``WAYBILL_AGENT_WORKFLOW_STATUSES``）。"""

    rows = await _shipping_group_messages_since(start, states=WAYBILL_AGENT_WORKFLOW_STATUSES)
    return [_message_time(row) for row in rows if _message_time(row) is not None]


def _sending_source_still_in_flight(
    matches: list[dict[str, Any]], in_flight_times: list[datetime], anchor: datetime | None, window: timedelta,
) -> bool:
    if any(str(match.get("parse_status") or "").strip() in WAYBILL_AGENT_WORKFLOW_STATUSES for match in matches):
        return True
    return isinstance(anchor, datetime) and any(abs(moment - anchor) <= window for moment in in_flight_times)


def _is_external_sf_route_waybill_match(match: dict[str, Any]) -> bool:
    parsed = logistics_policy().terms.external_parsed
    return bool(parsed) and str(match.get("parsed_type") or "").strip() == parsed


def _is_before_external_sf_route_anomaly_start(match: dict[str, Any]) -> bool:
    message_time = match.get("message_time")
    return isinstance(message_time, datetime) and message_time < datetime.fromisoformat(logistics_policy().anomaly_start)


def _as_business_naive_datetime(value: Any) -> datetime | None:
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is not None:
        return value.astimezone(BUSINESS_TIMEZONE).replace(tzinfo=None)
    return value


def _logistics_business_now() -> datetime:
    return datetime.now(BUSINESS_TIMEZONE).replace(tzinfo=None)


def waybill_missing_sync_due_at(message_time: Any) -> datetime | None:
    business_time = _as_business_naive_datetime(message_time)
    if business_time is None:
        return None
    business_date = business_time.date()
    if business_time.time() <= WAYBILL_MISSING_FIRST_CHECK_TIME:
        return datetime.combine(business_date, WAYBILL_MISSING_FIRST_CHECK_TIME)
    if business_time.time() <= WAYBILL_MISSING_LATE_CHECK_TIME:
        return datetime.combine(business_date, WAYBILL_MISSING_LATE_CHECK_TIME)
    return datetime.combine(business_date + timedelta(days=1), WAYBILL_MISSING_NEXT_DAY_CHECK_TIME)


def _waybill_missing_is_due(message_time: Any, *, now: datetime) -> bool:
    due_at = waybill_missing_sync_due_at(message_time)
    current_time = _as_business_naive_datetime(now)
    if due_at is None or current_time is None:
        return True
    return current_time >= due_at


def _waybill_missing_sync_evidence(message_time: Any, *, now: datetime) -> dict[str, Any]:
    current_time = _as_business_naive_datetime(now)
    due_at = waybill_missing_sync_due_at(message_time)
    evidence: dict[str, Any] = {
        "sync_check_policy": WAYBILL_MISSING_SYNC_POLICY,
    }
    if current_time is not None:
        evidence["anomaly_evaluated_at"] = current_time.isoformat(timespec="seconds")
    if due_at is not None:
        evidence["sync_due_at"] = due_at.isoformat(timespec="seconds")
        evidence["sync_due"] = current_time is None or current_time >= due_at
    return evidence


def _external_route_attempt_index() -> dict[str, dict[str, Any]]:
    configured = str(os.environ.get(SF_EXTERNAL_ROUTE_ENRICHMENT_STATUS_ENV) or "").strip()
    if configured:
        candidates = [Path(configured).expanduser()]
    else:
        candidates = [p for p in (DEFAULT_SF_EXTERNAL_ROUTE_LOCAL_STATUS_PATH, DEFAULT_SF_EXTERNAL_ROUTE_ENRICHMENT_STATUS_PATH) if p]
    for path in candidates:
        try:
            payload = json.loads(path.read_text(encoding="utf-8"))
        except (OSError, TypeError, ValueError, json.JSONDecodeError):
            continue
        enrichment = payload.get("sf_external_route_enrichment") if isinstance(payload, dict) else None
        attempts = enrichment.get("waybill_attempts") if isinstance(enrichment, dict) else None
        if isinstance(attempts, list):
            return {
                str(row.get("waybill_no") or "").strip().upper(): dict(row)
                for row in attempts
                if isinstance(row, dict) and str(row.get("waybill_no") or "").strip()
            }
    return {}


def _external_route_attempt_evidence(attempt: dict[str, Any] | None) -> dict[str, Any]:
    if not attempt:
        return {
            "route_query_status": "not_attempted",
            "route_query_status_label": "待首次查询",
        }
    status = str(attempt.get("status") or "query_failed")
    labels = {
        "phone_validation_error": "电话尾号校验失败",
        "no_route": "已查询，暂未返回路由",
        "query_failed": "顺丰路由查询失败",
        "route_found": "已查询到路由",
        "missing_check_phone": "缺少退货电话配置，未查询",
    }
    return {
        "route_query_status": status,
        "route_query_status_label": labels.get(status, status),
        "route_query_last_attempt_at": attempt.get("last_attempt_at"),
        "route_query_phone_suffixes_attempted": attempt.get("phone_suffixes_attempted") or [],
        "route_query_error_code": attempt.get("error_code") or None,
        "route_query_error_message": attempt.get("error_message") or None,
    }


async def build_logistics_anomalies(
    db: AsyncSession,
    *,
    days: int = 7,
    match_window_hours: int = 24,
    include_wechat_missing_sf: bool = True,
    now: datetime | None = None,
    external_routes_only: bool = False,
) -> list[dict[str, Any]]:
    cutoff = datetime.fromisoformat(logistics_policy().anomaly_start)
    window = timedelta(hours=match_window_hours)
    now = _as_business_naive_datetime(now) or _logistics_business_now()
    external_route_attempts = _external_route_attempt_index()
    erp = ErpClient.from_settings()
    docs = await erpnext_shipments.list_shipments(erp, filters=[["carrier", "=", "sf"]])
    native_docs = {doc["awb_number"]: doc for doc in docs}
    shipments = [erpnext_shipments.shipment_row(doc) for doc in docs]
    shipments = [
        row for row in shipments
        if max((value for value in (row.latest_event_time, row.order_time, row.pickup_time) if value),
               default=row.created_at or datetime.min) >= cutoff
    ]
    anchor_times = [_shipment_anchor_time(shipment) for shipment in shipments]
    wechat_start = min([cutoff - window, *[anchor - window for anchor in anchor_times if anchor]])
    wechat_index = await _wechat_waybill_index(db, start=wechat_start)
    in_flight_times = await _sales_source_in_flight_times(db, start=wechat_start)
    formal_rows = await erpnext_shipments.formal_waybill_rows(erp, include_evidence=True)
    business_index = _formal_match_index(
        [*formal_rows, *_stock_event_waybill_rows(await logistics_policy().stock_events(db, outbound_only=True), formal_rows)])
    match_index = {waybill_no: list(matches) for waybill_no, matches in wechat_index.items()}
    for waybill_no, matches in business_index.items():
        match_index.setdefault(waybill_no, []).extend(matches)
    shipment_by_waybill = {row.waybill_no: row for row in shipments}
    shipments_to_check = [] if external_routes_only else list(shipments)
    business_summaries = set()
    if shipments_to_check:
        checked = {shipment.waybill_no: shipment for shipment in shipments_to_check}
        business_summaries = checked.keys() & business_index.keys()
        business_summaries.update(await load_sales_return_case_bound_waybills(db, checked))
        business_summaries.update(row.waybill_no for row in shipments_to_check if row.return_attribution)
        for number in checked.keys() - business_summaries - business_index.keys():
            doc = await erp.get(erpnext_shipments.DOCTYPE, native_docs[number]["name"])
            if erpnext_shipments.links_for_display(doc):
                business_summaries.add(number)
    manual_delivered_infos = resolve_manual_delivered_infos(shipments_to_check)
    anomalies: list[dict[str, Any]] = []
    for shipment in shipments_to_check:
        direction = classify_shipment_direction(shipment.receiver_address)
        if (
            _shipment_marked_non_business(shipment)
            or _shipment_is_cancelled(shipment)
            or manual_delivered_infos.get(shipment.id) is not None
        ):
            continue
        anchor = _shipment_anchor_time(shipment)
        if isinstance(anchor, datetime) and anchor < cutoff:
            continue
        if direction == SHIPMENT_DIRECTION_RECEIVING:
            if shipment.waybill_no in business_summaries or business_index.get(shipment.waybill_no):
                continue
            anomalies.append(
                {
                    "type": "receiving_shipment_business_attribution_missing",
                    "severity": "warning",
                    "label": f"收货业务归属待确认 · {shipment.waybill_no}",
                    "detail": (
                        "顺丰系统已有该收货运单，但尚未与正式退货、采购或其他收货业务建立精确关联；"
                        "补齐正式业务中的同号运单后该异常会自动消除。"
                    ),
                    "waybill_no": shipment.waybill_no,
                    "carrier": "sf",
                    "business_time": anchor,
                    "shipment_id": shipment.id,
                    "source_message_id": None,
                    "related_path": "/logistics",
                    "evidence": {
                        "status_text": shipment.status_text,
                        "source": shipment.source,
                        "direction": direction,
                        "direction_label": shipment_direction_label(direction),
                        "item_summary": shipment.cargo_name,
                    },
                }
            )
            continue
        if direction != SHIPMENT_DIRECTION_SENDING:
            continue
        if not _sending_attribution_is_due(shipment, now=now):
            continue
        formal_matches = business_index.get(shipment.waybill_no, [])
        if shipment.waybill_no in business_summaries or formal_matches:
            continue
        evidence_matches = list(wechat_index.get(shipment.waybill_no, []))
        if _sending_source_still_in_flight(evidence_matches, in_flight_times, anchor, window):
            continue
        if evidence_matches:
            candidate_message_ids = sorted(
                {
                    int(match["message_id"])
                    for match in evidence_matches
                    if match.get("message_id") is not None
                }
            )
            anomalies.append(
                {
                    "type": "sending_shipment_business_attribution_missing",
                    "severity": "warning",
                    "label": f"发货业务归属待确认 · {shipment.waybill_no}",
                    "detail": (
                        "顺丰运单和微信来源已有同号证据，但尚未绑定正式销售、退货或外协业务；"
                        "微信同号只作为候选证据，不能代替正式业务 Owner。"
                    ),
                    "waybill_no": shipment.waybill_no,
                    "carrier": "sf",
                    "business_time": anchor,
                    "shipment_id": shipment.id,
                    "source_message_id": (
                        candidate_message_ids[0]
                        if len(candidate_message_ids) == 1
                        else None
                    ),
                    "related_path": "/messages/review",
                    "evidence": {
                        "status_text": shipment.status_text,
                        "source": shipment.source,
                        "direction": direction,
                        "direction_label": shipment_direction_label(direction),
                        "item_summary": shipment.cargo_name,
                        "candidate_message_ids": candidate_message_ids,
                        "wechat_exact_match_count": len(
                            wechat_index.get(shipment.waybill_no, [])
                        ),
                        "source_link_match_count": 0,
                        "formal_owner_match_count": len(formal_matches),
                        **_sending_attribution_grace_evidence(
                            shipment,
                            now=now,
                        ),
                    },
                }
            )
            continue
        # No source or formal Owner relation establishes a sales purpose here.
        # Keep the rule code so existing attention decisions retain their identity.
        label = f"寄件用途待确认 · {shipment.waybill_no}"
        detail = (
            "顺丰已有该寄件运单，但尚无同号来源或正式业务关联，请先确认寄件用途。"
            "属于公司业务时关联对应正式业务；仅在确认属于销售发货时补充销售发货依据。"
            "若确认是个人或非公司业务，可通过现有非业务确认入口处理。"
        )
        anomalies.append(
            {
                "type": "sf_waybill_missing_wechat_form",
                "severity": "warning",
                "label": label,
                "detail": detail,
                "waybill_no": shipment.waybill_no,
                "carrier": "sf",
                "business_time": anchor,
                "shipment_id": shipment.id,
                "source_message_id": None,
                "related_path": "/messages/review",
                "evidence": {
                    "status_text": shipment.status_text,
                    "source": shipment.source,
                        "direction": direction,
                        "direction_label": shipment_direction_label(direction),
                        "match_window_hours": match_window_hours,
                        "wechat_exact_match_count": len(
                            wechat_index.get(shipment.waybill_no, [])
                        ),
                    "source_link_match_count": 0,
                    **_sending_attribution_grace_evidence(
                        shipment,
                        now=now,
                    ),
                },
            }
        )
    if include_wechat_missing_sf:
        return_route_cases = {
            case["waybill_no"]: case
            for case in await collect_sales_return_route_candidates(db)
        }
        known_shipment_waybills: set[str] = set(shipment_by_waybill) | set(native_docs)
        for waybill_no, matches in match_index.items():
            recent_matches = [
                match
                for match in matches
                if match.get("message_time") is None or match["message_time"] >= cutoff
            ]
            if not recent_matches or waybill_no in known_shipment_waybills:
                continue
            return_case = return_route_cases.get(waybill_no)
            if return_case is not None:
                # 正式退货绑定的运单不落回销售群采集提示，也不进默认的
                # 外部路由分支；统一输出退货外部查询提示及实际尝试状态。
                anomalies.append(
                    _sales_return_external_route_anomaly(
                        return_case,
                        external_route_attempts.get(waybill_no),
                    )
                )
                continue
            external_route_matches = [
                match for match in recent_matches if _is_external_sf_route_waybill_match(match)
            ]
            if external_route_matches:
                if all(_is_before_external_sf_route_anomaly_start(match) for match in external_route_matches):
                    continue
                first = sorted(external_route_matches, key=lambda item: item.get("message_time") or datetime.min)[0]
                if not _waybill_missing_is_due(first.get("message_time"), now=now):
                    continue
                route = logistics_policy().external_route
                route_attempt_evidence = _external_route_attempt_evidence(
                    external_route_attempts.get(waybill_no)
                )
                anomalies.append(
                    {
                        "type": "external_sf_route_missing",
                        "severity": "info",
                        "label": f"外部顺丰路由待补 · {waybill_no}",
                        "detail": (
                            f"销售发货群或正式外加工记录出现{f'发往{route.recipient}的' if route.recipient else ''}外部顺丰单号，且已到补查时点；"
                            f"系统按 {route.check_phone} 查询，只有电话校验错误才依次回退 {'、'.join(route.fallback_phones)}；"
                            f"当前状态：{route_attempt_evidence['route_query_status_label']}。"
                        ),
                        "waybill_no": waybill_no,
                        "carrier": "sf",
                        "business_time": first["message_time"],
                        "shipment_id": None,
                        "sales_order_id": (first.get("evidence") or {}).get("sales_order_id"),
                        "procurement_id": (first.get("evidence") or {}).get("procurement_id"),
                        "event_id": (
                            (first.get("evidence") or {}).get("subcontracting_order")
                            or (first.get("evidence") or {}).get(logistics_policy().terms.stock_event_key)
                        ),
                        "source_message_id": first["message_id"],
                        "related_path": "/messages/review",
                        "evidence": {
                            "group_name": first["group_name"],
                            "parsed_type": first["parsed_type"],
                            "parse_status": first["parse_status"],
                            "external_route_source": SF_EXTERNAL_ROUTE_SOURCE,
                            "external_route_service_code": SF_EXTERNAL_ROUTE_SERVICE_CODE,
                            "check_phone_no": route.check_phone,
                            "check_phone_nos": [route.check_phone, *route.fallback_phones],
                            "source_type": first.get("source_type"),
                            "source_label": first.get("source_label"),
                            "source_evidence": first.get("evidence"),
                            **route_attempt_evidence,
                            **_waybill_missing_sync_evidence(first.get("message_time"), now=now),
                        },
                    }
                )
                continue
            if external_routes_only:
                continue
            business_matches = [
                match
                for match in recent_matches
                if str(match.get("source_type") or "") in {"sales_order", logistics_policy().terms.subcontract_source, logistics_policy().terms.stock_source}
            ]
            if business_matches:
                first = sorted(business_matches, key=lambda item: item.get("message_time") or datetime.min)[0]
                if not _waybill_missing_is_due(first.get("message_time"), now=now):
                    continue
                anomalies.append(
                    {
                        "type": "business_waybill_missing_sf_receipt",
                        "severity": "info",
                        "label": f"业务单号尚未入物流表 · {waybill_no}",
                        "detail": "正式销售或外加工记录里已有该顺丰单号，且已到补查时点；物流表还没有对应顺丰页面采集、导入或外部路由补录记录。",
                        "waybill_no": waybill_no,
                        "carrier": "sf",
                        "business_time": first["message_time"],
                        "shipment_id": None,
                        "source_message_id": first["message_id"],
                        "related_path": "/messages/review",
                        "evidence": {
                            "source_type": first.get("source_type"),
                            "source_label": first.get("source_label"),
                            "group_name": first["group_name"],
                            "parsed_type": first["parsed_type"],
                            "parse_status": first["parse_status"],
                            "match_window_hours": match_window_hours,
                            "source_evidence": first.get("evidence"),
                            **_waybill_missing_sync_evidence(first.get("message_time"), now=now),
                        },
                    }
                )
                continue
            first = min(recent_matches, key=lambda item: item.get("message_time") or datetime.min)
            if not _waybill_missing_is_due(first.get("message_time"), now=now):
                continue
            anomalies.append(
                {
                    "type": "wechat_waybill_missing_sf_receipt",
                    "severity": "info",
                    "label": f"销售群单号未入物流表 · {waybill_no}",
                    "detail": "销售发货群出现该顺丰单号，且已到补查时点；物流表里还没有对应顺丰页面采集、导入或外部路由补录记录。",
                    "waybill_no": waybill_no,
                    "carrier": "sf",
                    "business_time": first["message_time"],
                    "shipment_id": None,
                    "source_message_id": first["message_id"],
                    "related_path": "/messages/review",
                    "evidence": {
                        "group_name": first["group_name"],
                        "parsed_type": first["parsed_type"],
                        "parse_status": first["parse_status"],
                        "match_window_hours": match_window_hours,
                        **_waybill_missing_sync_evidence(first.get("message_time"), now=now),
                    },
                }
            )
    if include_wechat_missing_sf:
        for waybill_no in sorted(set(return_route_cases) - set(match_index)):
            # 不经过任何微信/销售群消息的正式退货候选同样输出外部查询提示，
            # 与调度器候选一致，不依赖图片解析或 Review 通过。
            anomalies.append(
                _sales_return_external_route_anomaly(
                    return_route_cases[waybill_no],
                    external_route_attempts.get(waybill_no),
                )
            )
    if not external_routes_only:
        anomalies.extend(await _business_missing_waybill_anomalies(db, start=cutoff, now=now))
    return sorted(
        anomalies,
        key=lambda item: (item.get("business_time") or datetime.min, item.get("waybill_no") or ""),
        reverse=True,
    )


def logistics_todo_key(rule, anomaly):
    subject = anomaly.get("waybill_no") or anomaly.get("row_key")
    return f"logistics:{rule}:{subject}" if subject else None


NATIVE_LOGISTICS_ATTENTION = {
    BUSINESS_SHIPMENT_MISSING_WAYBILL: ("业务单缺快递单号", "值班台先从群消息和运单台账核对；找不到时请所有者选处理方式。", "dashboard_only"),
    "business_waybill_missing_sf_receipt": ("业务单号尚未入物流表", "请核对业务单上的顺丰单号，查到后把运单补到物流台账。", "urgent_attention"),
    "wechat_waybill_missing_sf_receipt": ("销售群单号未入物流表", "请核对销售群里发的顺丰单号，查到后把运单补到物流台账。", "urgent_attention"),
    "receiving_shipment_business_attribution_missing": ("收货业务归属待确认", "这票收件还没认到是哪笔退货、采购或其他收货；查到了会自动挂上，确认没有就标“已确认没有单号”。不用催补。", "dashboard_only"),
    "sending_shipment_business_attribution_missing": ("发货业务归属待确认", "这票发货还没认到是哪笔销售、退货或外协；查到了会自动挂上，确认没有就标“已确认没有单号”，个人件标非公司业务。不用催补。", "dashboard_only"),
    "sf_waybill_missing_wechat_form": ("顺丰运单缺业务说明", "顺丰有这票，群里还没认到对应业务；查到了会自动挂上，确认没有就标“已确认没有单号”，个人件标非公司业务。不用催补。", "dashboard_only"),
}


async def _owner_confirmed_waybills(erp, doctype, names):
    names = sorted(set(names))
    confirmed = set()
    comment = _no_waybill_comment()
    for start in range(0, len(names), 100):
        comments = await erp.list("Comment", fields=["reference_name"], live=True, filters=[
            ["reference_doctype", "=", doctype], ["reference_name", "in", names[start:start + 100]],
            ["comment_type", "=", "Comment"], ["content", "=", comment],
        ])
        confirmed.update(row["reference_name"] for row in comments)
    return confirmed


def _document_waybill_check(doctype, doc):
    from backend.modules.sales_settlement.public import delivery_note_needs_no_waybill

    return (bool(doc.get("lr_no")) or bool(canonical_waybill(doc.get("tracking_no")))
            or (doctype == "Delivery Note" and (
                delivery_note_needs_no_waybill(doc)
                or _customer_is_waybill_exempt(doc.get("customer_name"))
                or _customer_is_waybill_exempt(doc.get("customer"))
            ))
            or any(_business_no_sf_required(doc.get(field) or "")
                   for field in ("instructions", "remarks")))


async def _waybill_originals(event, db):
    doctype, name = event.get("reference_doctype"), event.get("reference_name")
    _, _, identity = str(event.get("todo_key") or "").partition(f"logistics:{BUSINESS_SHIPMENT_MISSING_WAYBILL}:")
    kind, _, subject = identity.partition(":")
    terms = logistics_policy().terms
    if kind == terms.stock_source and not (doctype and name):
        for row in await logistics_policy().stock_events(db):
            if str(row.id) == subject and row.event_type == "outbound_processing":
                return [("Stock Entry", name) for name in row.stock_entries]
        return []
    if not (doctype and name):
        doctype = {"sales_order": "Delivery Note", terms.subcontract_source: "Subcontracting Order",
                   "purchase_receipt": "Purchase Receipt", "purchase_order": "Purchase Order",
                   "purchase_invoice": "Purchase Invoice", "procurement": "Purchase Receipt"}.get(kind)
        name = subject
    if doctype in ("Delivery Note", "Subcontracting Order", "Subcontracting Receipt", "Purchase Receipt",
                   "Purchase Order", "Purchase Invoice", "Stock Entry") and name:
        return [(doctype, name)]
    return []


async def shipment_waybill_resolved(event, *, db, owner_confirmation=""):
    """Read the linked active vouchers; record explicit owner confirmation in their native timeline."""
    from backend.modules.platform.operations.public import LedgerError, resolve_prior_name

    no_waybill = logistics_policy().no_waybill
    confirmed_by_owner = owner_confirmation.strip() in set(no_waybill.owner_confirmation_replies)
    originals = await _waybill_originals(event, db)
    if not originals:
        return False
    erp = ErpClient.from_settings()
    try:
        pending = []
        for doctype, name in originals:
            try:
                doc = await erp.get(doctype, name, live=True)
                if doc.get("docstatus") == 2:
                    current = await resolve_prior_name(erp, doctype, name)
                    if not current or current == name:
                        return False
                    name = current
                    doc = await erp.get(doctype, name, live=True)
            except LedgerError as exc:
                if exc.status_code == 404:
                    return False
                raise
            if doc.get("docstatus") != 1 or (doctype == "Delivery Note" and doc.get("is_return")):
                return False
            if not _document_waybill_check(doctype, doc) and not await _owner_confirmed_waybills(erp, doctype, [name]):
                pending.append((doctype, name))
        if not pending:
            return True
        if not confirmed_by_owner:
            return False
        actions = [{"op": "comment", "doctype": doctype, "name": name, "note": no_waybill.owner_confirmation_comment}
                   for doctype, name in pending]
        preview = await erp.apply(actions, preview=True)
        if preview["status"] != "already_done":
            await erp.apply(actions)
        for doctype, name in pending:
            if name not in await _owner_confirmed_waybills(erp, doctype, [name]):
                return False
        return True
    finally:
        await erp.close()


async def sync_logistics_todos(db: AsyncSession) -> None:
    """Keep the logistics owner's open events after a committed import."""
    config = logistics_todo_config()
    if not config:
        return
    start = datetime.fromisoformat(config["from"])
    async with read_request_scope():
        anomalies = await build_logistics_anomalies(db)
    erp = ErpClient.from_settings()
    try:
        opened = await erp.list("ToDo", fields=["bizhub_todo_key"], filters=[
            ["status", "=", "Open"], ["bizhub_todo_key", "like", "logistics:%"],
        ], live=True)
        open_keys = {row["bizhub_todo_key"] for row in opened}
        items = {}
        for anomaly in anomalies:
            rule = anomaly["type"]
            if rule not in NATIVE_LOGISTICS_ATTENTION:
                continue
            # 缺运单号时继续按报表原有的业务行键登记。
            if not (key := logistics_todo_key(rule, anomaly)):
                continue
            event_time = _as_business_naive_datetime(anomaly.get("business_time"))
            if key not in open_keys and (event_time is None or event_time < start):
                continue
            # 待办原因只写这条规则的大白话（所有者 11-30）；异常检查给页面的说明（detail）不再拼进来。
            lines = [
                f"对象：{anomaly['label']}", f"原因：{NATIVE_LOGISTICS_ATTENTION[rule][1]}",
            ]
            if anomaly.get("waybill_no"):
                lines.append(f"运单号：{anomaly['waybill_no']}")
            if event_time is not None:
                lines.append(f"业务时间：{event_time.isoformat()}")
            description = "<br>".join(escape(line, quote=False) for line in lines)
            # 有运单的待办挂到那张 ERPNext 运单上，页面按它办“标私人件”，不再按运单号另找。
            reference = ({"reference_doctype": erpnext_shipments.DOCTYPE, "reference_name": anomaly["shipment_id"]}
                         if anomaly.get("shipment_id") else {})
            if rule == BUSINESS_SHIPMENT_MISSING_WAYBILL:
                evidence = anomaly["evidence"]
                original = evidence.get("waybill_reference") or ("Delivery Note", evidence.get("delivery_note"))
                if original[1]:
                    reference = dict(zip(("reference_doctype", "reference_name"), original))
            items.setdefault(key, {"key": key, "description": description, **reference})
        await erp.apply([{
            "op": "sync_todos", "scope": "logistics", "roles": config["roles"], "items": list(items.values()),
            "preferred_recipient": settings.erpnext_reminder_user,
        }])
    finally:
        await erp.close()


async def sync_logistics_todos_after_import(db: AsyncSession) -> None:
    try:
        async with asyncio.timeout(15):
            await sync_logistics_todos(db)
    except Exception:
        logger.exception("顺丰运单已导入，物流待办同步失败，下次导入时重试")


async def shipment_references(db, *, waybills=None, recipient=None) -> list[tuple[int | str, str]]:
    if waybills is None and recipient is None:
        return []
    docs = await erpnext_shipments.list_shipments(
        ErpClient.from_settings(), waybills=waybills,
        filters=[["bizhub_logistics_receiver", "=", recipient]] if recipient is not None else [],
        fields=["name", "awb_number"],
    )
    return [(doc["name"], doc["awb_number"]) for doc in docs]


async def shipment_rows(db, *, waybills) -> list[Any]:
    """这些运单号的 ERPNext 运单（别的卡片显示物流用），最新动态在前。"""
    wanted = sorted({normalize_waybill(value) for value in waybills} - {""})
    if not wanted:
        return []
    docs = await erpnext_shipments.list_shipments(ErpClient.from_settings(), waybills=wanted)
    rows = [erpnext_shipments.shipment_row(doc) for doc in docs]
    return sorted(rows, key=lambda row: (row.latest_event_time or row.created_at or datetime.min, str(row.id)),
                  reverse=True)


async def read_waybill_owner_matches(db: AsyncSession, *, waybill_no: str, limit: int) -> dict[str, Any]:
    waybill_no = normalize_waybill(waybill_no)
    erp = ErpClient.from_settings()
    docs = await erpnext_shipments.list_shipments(erp, waybills=[waybill_no]) if waybill_no else []
    if len(docs) > 1:
        raise ValueError("同一运单号有多张记录，请核明承运方")
    doc = await erp.get(erpnext_shipments.DOCTYPE, docs[0]["name"]) if docs else {}
    row = erpnext_shipments.shipment_row(doc) if doc else None
    formal = await erpnext_shipments.formal_waybill_documents(erp, [waybill_no])
    shipment = {key: getattr(row, key) for key in (
        "id", "carrier", "waybill_no", "customer_order_no", "receiver_name", "status_text", "order_time",
    )} if row else None
    if shipment is not None:
        shipment.update(signed_time=row.signed_time, manual_delivery=row.manual_info)
    links = erpnext_shipments.links_for_display(doc, formal.get(waybill_no, ()))
    if row and row.return_attribution:
        links.append({"source_type": CUSTOMER_RETURN_ATTRIBUTION_SOURCE_TYPE, **row.return_attribution})
    return {
        "shipment": shipment,
        "source_links": links[:limit],
    }
