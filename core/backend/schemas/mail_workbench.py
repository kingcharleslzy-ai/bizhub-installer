from __future__ import annotations

from datetime import datetime
from typing import Any

from pydantic import BaseModel, Field


class MailAttachmentOut(BaseModel):
    id: int
    mail_message_id: int
    attachment_name: str | None = None
    content_type: str | None = None
    attachment_size: int | None = None
    evidence_type: str | None = None
    download_status: str | None = None
    source_saved_path: str | None = None
    artifact_path: str | None = None
    sha256: str | None = None
    preview_status: str | None = None
    has_artifact: bool = False
    workbook_preview_url: str | None = None


class MailReviewDecisionOut(BaseModel):
    case_explanation: dict[str, Any] | None = None
    id: int
    mail_message_id: int
    mail_attachment_id: int | None = None
    decision_status: str
    decision_type: str | None = None
    reviewer: str | None = None
    source: str
    final_data_json: str | None = None
    notes: str | None = None
    created_at: datetime
    reviewed_at: datetime | None = None


class MailBusinessLinkOut(BaseModel):
    id: int
    mail_message_id: int
    mail_attachment_id: int | None = None
    business_type: str
    business_key: str | None = None
    payload_json: str | None = None
    status: str
    created_at: datetime
    updated_at: datetime


class MailWorkbenchMessageOut(BaseModel):
    id: int
    source: str
    customer_key: str
    workflow_key: str
    external_message_id: str
    conversation_id: str | None = None
    folder: str | None = None
    received_at: datetime | None = None
    from_email: str | None = None
    from_name: str | None = None
    subject: str | None = None
    body_sha1: str | None = None
    sync_batch_id: str | None = None
    sync_source: str | None = None
    status: str
    agent_status: str
    agent_classification: str | None = None
    agent_confidence: float | None = None
    agent_summary: str | None = None
    agent_suggestion_json: str | None = None
    review_status: str
    review_reason: str | None = None
    action_hint: str | None = None
    mail_direction: str | None = None
    mail_direction_label: str | None = None
    display_sender: str | None = None
    display_summary: str | None = None
    created_at: datetime
    updated_at: datetime
    attachment_count: int = 0
    business_link_count: int = 0
    attachments: list[MailAttachmentOut] = []
    thread_group_key: str | None = None
    thread_group_count: int = 1
    thread_group_open_count: int = 1
    thread_group_attachment_count: int = 0
    thread_group_latest_at: datetime | None = None
    thread_group_classifications: list[str] = []
    technical_failure: dict[str, Any] | None = None
    canonical_projection: dict[str, Any] = Field(default_factory=dict)
    presentation_summary: dict[str, Any] = Field(default_factory=dict)
    workbench_capabilities: dict[str, Any] = Field(default_factory=dict)


class MailWorkbenchMessageDetailOut(MailWorkbenchMessageOut):
    body_text: str | None = None
    body_html: str | None = None
    display_body_text: str | None = None
    display_current_reply_text: str | None = None
    display_thread_context_text: str | None = None
    thread_context_messages: list[dict[str, Any]] = []
    review_decisions: list[MailReviewDecisionOut] = []
    business_links: list[MailBusinessLinkOut] = []
    canonical_data_json: str | None = None
    business_agent_decisions: list[dict[str, Any]] = Field(default_factory=list)
    presentation: dict[str, Any] = Field(default_factory=dict)


class MailWorkbenchReviewAction(BaseModel):
    review_status: str
    decision_type: str | None = None
    final_data_json: str | None = None
    reviewer: str = "admin"
    notes: str | None = None


class MailAgentRunAction(BaseModel):
    limit: int = 20


class MailAgentRunOut(BaseModel):
    status: str
    runtime_fingerprint: str | None = None
    processed: int = 0
    review_count: int = 0
    write_count: int = 0
    results: list[dict[str, Any]] = Field(default_factory=list)
    first_round_token_budget: int | None = None
