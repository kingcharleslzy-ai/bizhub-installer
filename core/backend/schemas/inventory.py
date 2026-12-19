"""库存模块 schemas."""

from datetime import date, datetime
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field

from .source_trace import SourceTraceOut


class InventoryCreate(BaseModel):
    item_type: str
    item_name: str
    crystal_type: str | None = None
    quantity: Decimal = Decimal("0")
    unit: str = "个"
    location: str | None = None


class InventoryOut(InventoryCreate):
    id: int
    updated_at: datetime
    model_config = {"from_attributes": True}


class InventoryTransactionCreate(BaseModel):
    inventory_id: int
    type: str
    quantity: Decimal
    reason: str | None = None
    operator: str | None = None


class InventoryTransactionOut(InventoryTransactionCreate):
    id: int
    timestamp: datetime
    model_config = {"from_attributes": True}






class InventoryAnomalyOut(BaseModel):
    type: str
    severity: str
    scope: str
    label: str
    detail: str
    crystal_id: str | None = None
    furnace_no: int | None = None
    business_date: date | None = None
    event_id: int | None = None
    source_message_id: int | None = None
    evidence: dict[str, Any] = Field(default_factory=dict)
    related_path: str | None = None
    source_trace: SourceTraceOut | None = None
    occurrence_key: str = ""
    rule_id: str = ""
    subject_ref: str = ""
    attention_subject: dict[str, Any] | None = None
