from datetime import date, datetime
from typing import Any, Literal

from pydantic import BaseModel, Field


class SupervisorTodayBriefOut(BaseModel):
    business_date: date
    kind: Literal["news", "market", "brief", "none"] = "none"
    label: str = ""
    title: str = ""
    sub: str = ""
    summary: str = ""
    source_label: str = ""
    source_url: str | None = None
    published_date: date | None = None


class SupervisorAlertOut(BaseModel):
    severity: str
    module: str
    title: str
    message: str
    detected_at: str | None = None


class SupervisorStatusOut(BaseModel):
    overall_status: str = "ok"
    generated_at: str | None = None
    status_text: str = ""
    alerts: list[SupervisorAlertOut] = []
    checks: dict[str, Any] = {}
    module_digests: dict[str, Any] = {}


class SupervisorMessageOut(BaseModel):
    id: int
    role: str
    severity: str = "info"
    content: str
    created_at: datetime
    meta: dict[str, Any] = {}


class SupervisorBootstrapOut(BaseModel):
    snapshot: SupervisorStatusOut
    messages: list[SupervisorMessageOut] = []
    next_before_id: int | None = None


class SupervisorDockContextIn(BaseModel):
    view_id: str | None = Field(default=None, max_length=120)
    params: dict[str, str] = {}
    query: dict[str, str] = {}
    surface: str | None = Field(default=None, max_length=20)


class SupervisorChatIn(BaseModel):
    content: str = Field(min_length=1, max_length=4000)
    task_id: int | None = Field(default=None, ge=1)
    # Web Dock only; absent fields keep the legacy shared supervisor record.
    conversation_id: str | None = Field(default=None, min_length=1, max_length=64)
    client_id: str | None = Field(default=None, min_length=1, max_length=64)
    turn_id: str | None = Field(default=None, min_length=1, max_length=64)
    ui_revision: int | None = Field(default=None, ge=0)
    context: SupervisorDockContextIn | None = None


class SupervisorUiReceiptIn(BaseModel):
    conversation_id: str = Field(min_length=1, max_length=64)
    client_id: str = Field(min_length=1, max_length=64)
    turn_id: str = Field(min_length=1, max_length=64)
    action_id: str = Field(min_length=1, max_length=64)
    status: str = Field(min_length=1, max_length=20)
    reason: str | None = Field(default=None, max_length=200)
    applied_query: dict[str, Any] = {}


class SupervisorPinIn(BaseModel):
    """A pin references a table already shown to this account; rows never come from the client."""

    message_id: int = Field(ge=1)
    action_id: str = Field(min_length=1, max_length=64)


class SupervisorResolveViewIn(BaseModel):
    text: str = Field(min_length=1, max_length=200)
    context: SupervisorDockContextIn | None = None


class SupervisorChatOut(BaseModel):
    user_message: SupervisorMessageOut
    assistant_message: SupervisorMessageOut
    snapshot: SupervisorStatusOut


class SupervisorHistoryOut(BaseModel):
    messages: list[SupervisorMessageOut] = []
    next_before_id: int | None = None


class SupervisorAlertsOut(BaseModel):
    overall_status: str = "ok"
    generated_at: str | None = None
    critical_count: int = 0
    warning_count: int = 0
    alerts: list[SupervisorAlertOut] = []


class SupervisorWechatEventOut(BaseModel):
    id: str
    event_type: str
    direction: str
    recipient_name: str | None = None
    severity: str = "info"
    status: str
    content: str = ""
    source: str = ""
    due_at: datetime | None = None
    sent_at: datetime | None = None
    received_at: datetime | None = None
    external_message_ids: list[str] = []
    related_supervisor_message_id: int | None = None
    error: str | None = None
    meta: dict[str, Any] = {}
    created_at: datetime
    updated_at: datetime | None = None


class SupervisorWechatEventsOut(BaseModel):
    events: list[SupervisorWechatEventOut] = []
    next_before_id: str | None = None
    # 同一组筛选下的推送记录总条数（未分页、未合并同类告警）。
    total: int = 0


class SupervisorWechatBootstrapOut(BaseModel):
    snapshot: SupervisorStatusOut
    alert_summary: SupervisorAlertsOut
    today_briefs: list[dict[str, Any]] = []
    recent_events: list[SupervisorWechatEventOut] = []
    next_before_id: str | None = None
    channel_status: dict[str, Any] = {}
    health_coverage: list[dict[str, Any]] = []
