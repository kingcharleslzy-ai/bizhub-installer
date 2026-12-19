"""微信消息采集 Pydantic schemas."""

from typing import Any, Literal

from pydantic import BaseModel, Field, field_validator

from backend.modules.platform.agent_runtime.agent_bundle_path_service import (
    validate_agent_bundle_name,
)


class BusinessSourceCorrectionPreviewAction(BaseModel):
    source_message_id: int = Field(gt=0)
    record_type: str = Field(min_length=1, max_length=80)
    edited_payload: dict[str, Any]


class BusinessSourceCorrectionPreviewOut(BaseModel):
    status: str
    can_apply: bool = False
    source_message_id: int
    record_type: str
    normalized_facts: dict[str, Any] = Field(default_factory=dict)
    proposed_changes: dict[str, Any] | None = None
    inventory_delta: dict[str, Any] = Field(default_factory=dict)
    risks: list[dict[str, Any]] = Field(default_factory=list)
    expected_tables: list[str] = Field(default_factory=list)
    command_hash: str
    correction_token: str
    expires_in_seconds: int


class BusinessSourceCorrectionApplyAction(BaseModel):
    correction_token: str = Field(min_length=1)


class BusinessSourceCorrectionApplyOut(BaseModel):
    status: str
    decision_id: str | None = None
    record_type: str | None = None
    source_message_id: int | None = None
    owner_command_hash: str | None = None
    readback: dict[str, Any] | None = None
    review_projection: dict[str, Any] | None = None
    risks: list[dict[str, Any]] = Field(default_factory=list)


class GrowthImageAgentRunAction(BaseModel):
    business_date: str
    bundle_name: str | None = None

    @field_validator("bundle_name")
    @classmethod
    def validate_bundle_name(cls, value: str | None) -> str | None:
        return validate_agent_bundle_name(value) if value is not None else None


class GrowthFurnaceResult(BaseModel):
    message_id: int
    furnace_no: int
    stages: list[str]
    outcome: Literal["applied", "duplicate", "review"]
    review_id: int | None
    reasons: list[str]


class GrowthImageAgentRunOut(BaseModel):
    business_date: str
    status: str
    runtime_fingerprint: str | None = None
    processed_message_ids: list[int] = Field(default_factory=list)
    batch_count: int = 0
    review_count: int = 0
    write_count: int = 0
    growth_furnace_results: list[GrowthFurnaceResult] = Field(default_factory=list)
    growth_furnace_summary_zh: str | None = None
    usage: dict[str, int] = Field(default_factory=dict)
    first_round_token_budget: int | None = None
    agent_claim: dict[str, Any] = Field(default_factory=dict)


class ProcessingChainAgentRunAction(BaseModel):
    business_date: str
    bundle_name: str | None = None

    @field_validator("bundle_name")
    @classmethod
    def validate_bundle_name(cls, value: str | None) -> str | None:
        return validate_agent_bundle_name(value) if value is not None else None


class ProcessingChainAgentRunOut(BaseModel):
    business_date: str
    status: str
    runtime_fingerprint: str | None = None
    processed_message_ids: list[int] = Field(default_factory=list)
    batch_count: int = 0
    review_count: int = 0
    write_count: int = 0
    usage: dict[str, int] = Field(default_factory=dict)
    first_round_token_budget: int | None = None
    agent_claim: dict[str, Any] = Field(default_factory=dict)


class TradeLedgerAgentRunAction(BaseModel):
    business_date: str
    bundle_name: str | None = None

    @field_validator("bundle_name")
    @classmethod
    def validate_bundle_name(cls, value: str | None) -> str | None:
        return validate_agent_bundle_name(value) if value is not None else None


class TradeLedgerAgentRunOut(BaseModel):
    business_date: str
    status: str
    runtime_fingerprint: str | None = None
    processed_message_ids: list[int] = Field(default_factory=list)
    batch_count: int = 0
    review_count: int = 0
    write_count: int = 0
    usage: dict[str, int] = Field(default_factory=dict)
    first_round_token_budget: int | None = None
    agent_claim: dict[str, Any] = Field(default_factory=dict)
