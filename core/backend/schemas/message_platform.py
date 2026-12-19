from __future__ import annotations

from datetime import date, datetime
from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field, model_validator


class MessagePlatformSummaryOut(BaseModel):
    mail_availability: dict[str, Any] = Field(default_factory=dict)
    pending_total: int = 0
    action_total: int = 0
    failed_total: int = 0
    notice_total: int = 0
    needs_review_total: int = 0
    reply_required_total: int = 0
    pending_by_channel: dict[str, int] = Field(default_factory=dict)
    action_by_channel: dict[str, int] = Field(default_factory=dict)
    failed_by_channel: dict[str, int] = Field(default_factory=dict)
    notice_by_channel: dict[str, int] = Field(default_factory=dict)
    needs_review_by_channel: dict[str, int] = Field(default_factory=dict)
    reply_required_by_channel: dict[str, int] = Field(default_factory=dict)
    pending_breakdown: dict[str, Any] = Field(default_factory=dict)
    wechat_groups: list[dict[str, Any]] = Field(default_factory=list)
    wechat_latest_message_at: datetime | None = None
    mail_sync: dict[str, Any] = Field(default_factory=dict)
    canonical_projection: dict[str, Any] = Field(default_factory=dict)
    # 读的是后台算好的快照时标注生成时间；超过阈值还没等来后台刷新时
    # 标 stale。同步现算路径保持默认值。
    summary_generated_at: str | None = None
    summary_stale: bool = False


class AiPatrolCaseOut(BaseModel):
    case_id: str
    source_identity: dict[str, Any] = Field(default_factory=dict)
    answer_binding: dict[str, Any] = Field(default_factory=dict)
    subject_refs: list[str] = Field(default_factory=list)
    event_key: str
    event_kind: str = ""
    module: str = "ops"
    outcome: str
    status: str
    needs_human: bool = False
    summary: str
    question: str | None = None
    source_route: str = "/supervisor"
    delivery_fingerprint: str | None = None
    delivery_status: str | None = None
    answer_status: str | None = None
    answer_error: str | None = None
    processing_stage: str | None = None
    processing_stage_label: str | None = None
    status_projection: dict[str, Any] | None = None
    last_activity_at: datetime
    latest_answer: dict[str, Any] | None = None
    answers: list[dict[str, Any]] | None = None
    decision_request: dict[str, Any] | None = None
    evidence: dict[str, Any] | None = None
    standing_policy_options: list[dict[str, str]] = Field(default_factory=list)
    wechat_delivery: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[Any] = Field(default_factory=list)
    verification: list[Any] = Field(default_factory=list)
    created_at: datetime
    updated_at: datetime
    completed_at: datetime | None = None


class AiPatrolSummaryOut(BaseModel):
    open_total: int = 0
    needs_human_total: int = 0
    processing_total: int = 0
    closed_total: int = 0
    by_outcome: dict[str, int] = Field(default_factory=dict)


class StandingPolicySelection(BaseModel):
    policy_key: str = Field(min_length=1, max_length=100)
    status: Literal["active", "revoked"]


class AiPatrolAnswerItem(BaseModel):
    question_id: str = Field(min_length=1, max_length=20)
    option_id: str | None = Field(default=None, min_length=1, max_length=10)
    free_text: str | None = Field(default=None, min_length=1, max_length=2000)


class AiPatrolAnswerIn(BaseModel):
    event_key: str
    expected_delivery_fingerprint: str = Field(min_length=1, max_length=80)
    answer: str | None = Field(default=None, min_length=1, max_length=4000)
    answers: list[AiPatrolAnswerItem] | None = None
    standing_policy: StandingPolicySelection | None = None

    @model_validator(mode="after")
    def require_answer_channel(self) -> "AiPatrolAnswerIn":
        if not (self.answer and self.answer.strip()) and not self.answers:
            raise ValueError("answer or answers is required")
        return self


class AiPatrolAnswerOut(BaseModel):
    status: str
    case_id: str
    event_key: str
    answer_id: str


class AiPatrolManualCloseIn(BaseModel):
    event_key: str
    note: str = Field(default="", max_length=500)


class AiPatrolManualCloseOut(BaseModel):
    status: str
    case_id: str
    event_key: str
    case: AiPatrolCaseOut


class NotificationSwitchSetIn(BaseModel):
    key: str = Field(min_length=1, max_length=80)
    enabled: bool


class NotificationSwitchesOut(BaseModel):
    wechat_followup: bool = False
    runtime_alert: bool = True
    daily_brief: bool = True
    switches: dict[str, bool] = Field(default_factory=dict)
    external_connectors: dict[str, bool] = Field(default_factory=dict)
    updated_at: str | None = None
    updated_by: str | None = None


class WorkItemActionIn(BaseModel):
    """统一处理入口：一条待办 + 一个处理；执行时带回预览指纹。"""

    item_key: str = Field(min_length=1, max_length=300)
    action_id: str = Field(min_length=1, max_length=40)
    note: str | None = Field(default=None, max_length=1000)
    expected_preview_hash: str | None = Field(default=None, max_length=64)


class SubmissionActionIn(BaseModel):
    model_config = {"extra": "forbid"}
    receipt: int = Field(gt=0)
    movement: dict
    expected_preview_hash: str | None = Field(default=None, min_length=64, max_length=64)


class FeeEntryIn(BaseModel):
    """独立手续费：从一条已导入的资金支出流水建凭证并核上，金额、币种取流水原值。"""
    model_config = {"extra": "forbid"}
    bank_transaction: str = Field(min_length=1, max_length=140)
    fee_account: str = Field(min_length=1, max_length=140)
    posting_date: date | None = None
    expected_preview_hash: str | None = Field(default=None, min_length=64, max_length=64)


class TransferReconcileIn(BaseModel):
    """一张已有内部划转付款单，分别对两侧银行流水。"""
    model_config = {"extra": "forbid"}
    payment_entry: str = Field(min_length=1, max_length=140)
    bank_transactions: list[str] = Field(min_length=1, max_length=2)
    expected_preview_hash: str | None = Field(default=None, min_length=64, max_length=64)


class ReceiptClaimIn(BaseModel):
    """回单截图声称的一笔：按资金账户、机构流水号、方向金额对正式流水和付款单，不据此建款。"""
    model_config = {"extra": "forbid"}
    bank_account: str = Field(min_length=1, max_length=140)
    currency: str = Field(min_length=3, max_length=3)
    reference: str = Field(default="", max_length=140)
    direction: Literal["in", "out"]
    amount: Decimal = Field(gt=0, max_digits=18, decimal_places=2)
    record_todo: bool = False


class ExpenseClaimIn(BaseModel):
    """不装人事模块的费用报销一步：待审批、批准、已付；无金额的办公资料只留记录。"""
    model_config = {"extra": "forbid"}
    claim_ref: str = Field(min_length=6, max_length=140)
    employee: str = Field(min_length=1, max_length=140)
    stage: Literal["submitted", "approved", "paid"]
    amount: Decimal | None = Field(default=None, gt=0, max_digits=18, decimal_places=2)
    expense_account: str = Field(default="", max_length=140)
    payable_account: str = Field(default="", max_length=140)
    paid_from: str = Field(default="", max_length=140)
    payment_reference: str = Field(default="", max_length=140)
    posting_date: date | None = None
    approver: str = Field(default="", max_length=140)
    purpose: Literal["expense", "supplier_prepayment"] = "expense"
    cost_center: str = Field(default="", max_length=140)
    expected_preview_hash: str | None = Field(default=None, min_length=64, max_length=64)
