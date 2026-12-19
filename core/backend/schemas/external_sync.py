"""Schemas for the external sync control-plane API."""

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class ExternalSyncFreshnessOut(BaseModel):
    status: str = "unknown"
    max_age_minutes: int | None = None
    age_minutes: float | None = None


class ExternalSyncLinksOut(BaseModel):
    business_page: str | None = None
    contract: str | None = None
    runbook: str | None = None


class ExternalSyncSourceStatusOut(BaseModel):
    source_key: str
    display_name: str
    category: str = "external_sync"
    runtime_service_key: str | None = None
    coverage_name: str | None = None
    ok: bool
    status: str
    severity: str
    stage: str
    checked_at: datetime | str | None = None
    last_success_at: datetime | str | None = None
    last_data_at: datetime | str | None = None
    next_run_at: datetime | str | None = None
    schedule_label: str
    consecutive_failures: int = 0
    first_failed_at: datetime | str | None = None
    error_code: str | None = None
    error_message_zh: str | None = None
    needs_human: bool = False
    human_action_zh: str | None = None
    hard_failure: bool = False
    alert_eligible: bool = False
    alert_reason_zh: str | None = None
    counts: dict[str, Any] = Field(default_factory=dict)
    freshness: ExternalSyncFreshnessOut = Field(default_factory=ExternalSyncFreshnessOut)
    links: ExternalSyncLinksOut = Field(default_factory=ExternalSyncLinksOut)
    detail: dict[str, Any] = Field(default_factory=dict)


class ExternalSyncSummaryOut(BaseModel):
    total: int
    ok: int
    warning: int
    error: int
    blocked: int
    needs_human: int
    hard_failure: int = 0
    alert_eligible: int = 0
    stale: int


class ExternalSyncStatusPayloadOut(BaseModel):
    checked_at: datetime | str
    status: str
    summary: ExternalSyncSummaryOut
    sources: list[ExternalSyncSourceStatusOut]
    connector_hub: dict[str, Any] = Field(default_factory=dict)
    contract: dict[str, Any] = Field(default_factory=dict)


class ExternalSyncBusinessAttentionOut(BaseModel):
    contract: str = "external-sync.business-attention.v1"
    modules: list[dict[str, Any]] = Field(default_factory=list)
