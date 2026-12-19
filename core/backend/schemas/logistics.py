"""物流模块 schemas."""

from datetime import datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field


class LogisticsShipmentPresentationOut(BaseModel):
    """物流 Owner 给出的人话口径（logistics_presentation.shipment_presentation），列表与卡片共用。"""

    kind: str
    party: str
    party_known: bool
    crystal: str
    goods: str
    state: str
    date: str
    stale_days: int
    stale: bool
    status_sentence: str
    headline: str
    moving_sentence: str
    manual_delivered: bool
    return_unmatched: bool


class LogisticsShipmentOut(BaseModel):
    id: int | str
    card_ref: str | None = None
    carrier: str
    waybill_no: str
    sf_order_id: str | None = None
    customer_order_no: str | None = None
    monthly_account: str | None = None
    pay_method: str | None = None
    product_type: str | None = None
    cargo_name: str | None = None
    business_product_summary: str | None = None
    # 固定枚举：sale / coating_out / coating_back / platinum_out /
    # platinum_back / customer_return / private / other。
    business_kind: str | None = None
    # 对方系统登记名（关联业务主数据或地址匹配到的主体；都无则空）。
    counterparty_name: str | None = None
    sender_name: str | None = None
    sender_phone_masked: str | None = None
    sender_address: str | None = None
    receiver_name: str | None = None
    receiver_phone_masked: str | None = None
    receiver_address: str | None = None
    direction: str
    direction_label: str
    # 人工确认已收到（route_remark 标记口径）：active 时展示状态为
    # “已收到（人工确认）”，顺丰未签收时 signed_time 对外置为人工收到日期。
    manual_delivered: bool = False
    manual_delivered_at: str | None = None
    delivery_confirmed_by: str | None = None
    status_code: str | None = None
    status_text: str | None = None
    route_remark: str | None = None
    order_time: datetime | None = None
    pickup_time: datetime | None = None
    signed_time: datetime | None = None
    latest_event_time: datetime | None = None
    freight_fee: Decimal | None = None
    weight_kg: Decimal | None = None
    source: str | None = None
    created_at: datetime
    updated_at: datetime
    presentation: LogisticsShipmentPresentationOut | None = None
    model_config = {"from_attributes": True}


class LogisticsSfLaasOrderIn(BaseModel):
    waybill_no: str
    sf_order_id: str | None = None
    customer_order_no: str | None = None
    monthly_account: str | None = None
    pay_method: str | None = None
    product_type: str | None = None
    cargo_name: str | None = None
    sender_name: str | None = None
    sender_phone: str | None = None
    sender_address: str | None = None
    receiver_name: str | None = None
    receiver_phone: str | None = None
    receiver_address: str | None = None
    status_code: str | None = None
    status_text: str | None = None
    route_remark: str | None = None
    order_time: datetime | str | None = None
    pickup_time: datetime | str | None = None
    signed_time: datetime | str | None = None
    latest_event_time: datetime | str | None = None
    freight_fee: Decimal | str | float | int | None = None
    weight_kg: Decimal | str | float | int | None = None
    source_order_no: str | None = None
    raw: dict[str, Any] | None = None


class LogisticsSfLaasImportRequest(BaseModel):
    orders: list[LogisticsSfLaasOrderIn] = Field(default_factory=list)
    source: str = "sf_laas_page"


class LogisticsSfLaasImportResult(BaseModel):
    source: str
    received: int
    imported: int
    created: int
    updated: int
    skipped: int
    waybills: list[str] = Field(default_factory=list)


class LogisticsAnomalyOut(BaseModel):
    type: str
    severity: str
    label: str
    detail: str
    waybill_no: str
    carrier: str = "sf"
    business_time: datetime | None = None
    source_message_id: int | None = None
    shipment_id: int | str | None = None
    related_path: str | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    occurrence_key: str = ""
    rule_id: str = ""
    subject_ref: str = ""
    attention_subject: dict[str, Any] | None = None


class LogisticsNonBusinessMarkRequest(BaseModel):
    scope: str = Field(default="personal", pattern="^(personal|non_business)$")
    reason: str | None = None
    reviewer: str = "admin"


class LogisticsNonBusinessMarkResult(BaseModel):
    shipment_id: int | str
    waybill_no: str
    changed: bool
    markers: list[str] = Field(default_factory=list)
    route_remark: str | None = None
    shipment: LogisticsShipmentOut


class LogisticsManualDeliveredConfirmRequest(BaseModel):
    # 收到日期（YYYY-MM-DD），留空 = 执行当天。
    delivered_date: str | None = Field(None, pattern=r"^\d{4}-\d{2}-\d{2}$")
    note: str | None = Field(None, max_length=500)
    confirmed_by: str = Field("admin", max_length=120)


class LogisticsManualDeliveredRevokeRequest(BaseModel):
    revoked_by: str = Field("admin", max_length=120)
    reason: str | None = Field(None, max_length=500)


class LogisticsManualDeliveredResult(BaseModel):
    shipment_id: int | str
    waybill_no: str
    changed: bool
    manual_delivered: bool
    manual_delivered_at: str | None = None
    delivery_confirmed_by: str | None = None
    route_remark: str | None = None
    shipment: LogisticsShipmentOut
