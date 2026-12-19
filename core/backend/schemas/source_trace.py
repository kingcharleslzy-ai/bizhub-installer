"""Shared row source trace and business edit schemas."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class SourceTraceOut(BaseModel):
    source_type: str = "unknown"
    source_label: str | None = None
    wechat_message_id: int | None = None
    image_message_id: int | None = None
    has_image: bool = False
    image_url: str | None = None
    workbench_url: str | None = None
    source_message_id: str | None = None
    group_name: str | None = None
    sender: str | None = None
    wechat_timestamp: datetime | None = None
    note: str | None = None


class BusinessEditMetaOut(BaseModel):
    dataset_key: str | None = None
    row_key: str | None = None
    has_override: bool = False
    editor: str | None = None
    reason: str | None = None
    updated_at: datetime | None = None
    impacts: list[dict[str, Any]] = Field(default_factory=list)


class BusinessEditImpactOut(BaseModel):
    level: str
    code: str
    message: str


class BusinessEditPreviewRequest(BaseModel):
    dataset_key: str
    row_key: str
    patch: dict[str, Any]
    reason: str | None = None
    editor: str | None = None


class BusinessEditPreviewOut(BaseModel):
    dataset_key: str
    row_key: str
    can_apply: bool
    impacts: list[BusinessEditImpactOut] = Field(default_factory=list)
    normalized_patch: dict[str, Any] = Field(default_factory=dict)
    original_row: dict[str, Any] = Field(default_factory=dict)


class BusinessEditApplyRequest(BusinessEditPreviewRequest):
    acknowledge_warnings: bool = False


class BusinessEditApplyOut(BaseModel):
    dataset_key: str
    row_key: str
    saved: bool
    live_saved_at: datetime
    preview: BusinessEditPreviewOut
    edit_meta: BusinessEditMetaOut
