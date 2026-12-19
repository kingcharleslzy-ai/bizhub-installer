"""销售模块 schemas."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class SalesActivityTotalsOut(BaseModel):
    sale_count: int = 0
    row_count: int = 0
    receivable_total: float | None = 0.0


class SalesActivityMonthOut(BaseModel):
    month: str
    # 键为 all / rough / slice：页面切品类只换口径，不再自己相加。
    totals: dict[str, SalesActivityTotalsOut] = Field(default_factory=dict)
    rows: list[dict[str, Any]] = Field(default_factory=list)


class SalesHomepageActivityOut(BaseModel):
    """销售流水（销售 Owner 合并"一笔"、算应收和月合计，页面只排版）."""

    ledger_status: str = "connected"
    contract: str = "sales.homepage-activity.v2"
    year_scope: int = 2026
    year: int = 2026
    is_current_year: bool = True
    search: str | None = None
    order_total: int = 0
    truncated: bool = False
    # 全年合计与逐月笔数不随搜索变化（页头"全年 N 笔、本月 N 笔"）。
    year_totals: dict[str, SalesActivityTotalsOut] = Field(default_factory=dict)
    sale_count_by_month: dict[str, int] = Field(default_factory=dict)
    totals: dict[str, SalesActivityTotalsOut] = Field(default_factory=dict)
    months: list[SalesActivityMonthOut] = Field(default_factory=list)
    # 本年全年读后台快照时的生成时间（UTC）与是否过期；现算返回时为空。
    activity_generated_at: str | None = None
    activity_stale: bool = False


class SliceSalesReturnOrigin(BaseModel):
    doctype: Literal["Delivery Note", "Sales Invoice"]
    name: str = Field(min_length=1)
    line: str | None = None


class SalesReturnCaseItemInput(BaseModel):
    item_index: int | None = Field(default=None, ge=0)
    item_name: str = Field(default="", max_length=240)
    spec: str = Field(default="", max_length=240)
    crystal_id: str = Field(default="", max_length=80)
    claimed_quantity: Decimal | None = None
    claimed_unit: str = Field(default="", max_length=40)
    claimed_weight_g: Decimal | None = Field(default=None, ge=0)
    claimed_deduction_percentage: Decimal | None = Field(
        default=None, ge=0, le=100
    )
    external_crystal_id: str | None = Field(default=None, max_length=80)
    return_origin: SliceSalesReturnOrigin | None = None
    confirmed_amount: Decimal | None = Field(default=None, gt=0)
    original_weight_g: Decimal | None = Field(default=None, ge=0)
    actual_weight_g: Decimal | None = Field(default=None, ge=0)
    inventory_movement_id: int | None = Field(default=None, ge=1)
    physical_return_required: bool | None = None
    notes: str = Field(default="", max_length=2000)


class SalesReturnCaseEventCommand(BaseModel):
    event_type: Literal[
        "accepted",
        "dispatched",
        "received_pending_weigh",
        "weighed",
        "closed",
    ]
    event_at: datetime | date | None = None
    actual_received_weight_g: Decimal | None = Field(default=None, ge=0)
    items: list[SalesReturnCaseItemInput] = Field(default_factory=list)
    source_channel: Literal["mail", "wechat", "manual", "logistics"] = "manual"
    source_id: str = Field(default="", max_length=160)
    mismatch_note: str = Field(default="", max_length=2000)
    notes: str = Field(default="", max_length=2000)
    preview_hash: str = Field(default="", max_length=64)
    allow_write: bool = False
