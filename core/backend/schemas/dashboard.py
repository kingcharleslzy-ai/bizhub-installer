"""看板 Pydantic schemas."""

from decimal import Decimal
from typing import Any, Literal

from pydantic import BaseModel, Field


class ControlRoomMetric(BaseModel):
    label: str
    value: str
    unit: str = ""
    tone: str = "neutral"
    # 口径编号：在通用口径表（模块清单 agent_context.metrics）里登记的 metric_id。
    metric_id: str = ""
    # 这个数的一句注明（比如从哪天起记、哪些不算在里面），显示在数下面一行小字；没有就空。
    note: str = ""


class ControlRoomModule(BaseModel):
    key: str
    title: str
    group: str
    route: str
    primary_label: str
    primary_value: str
    primary_unit: str = ""
    status: str = "ok"
    anomaly_count: int = 0
    formal_subject_count: int = 0
    current_anomaly_count: int = 0
    formal_anomaly_refs: list[str] = Field(default_factory=list)
    retained_attention_count: int = 0
    retained_attention_refs: list[str] = Field(default_factory=list)
    severity: str = "ok"
    summary: str = ""
    display_summary: str = ""
    why_watch: str = ""
    freshness: str = ""
    trend_label: str = ""
    scene_asset: str | None = None
    metrics: list[ControlRoomMetric] = Field(default_factory=list)
    # 大屏画图用的结构化小事实（工序台数、规格片数等），只放汇总，不放明细行。
    facts: dict[str, Any] = Field(default_factory=dict)
    # 本栏各处数字的口径编号：键是字段名（primary_value、summary、facts.daily_cutting 等）。
    metric_ids: dict[str, str] = Field(default_factory=dict)
    # 点开看大数背后逐条要的读权限；空＝这一栏没有明细可看，大屏上不能点（所有者 12-09：点开只把同样的数再摆一遍没意义）。
    origin_permission: str = ""


class ControlRoomOriginVoucher(BaseModel):
    doctype: str
    name: str


class ControlRoomOriginObject(BaseModel):
    # 全站对象卡入口（ObjectLink）的参数：炉次卡给签名的 card_ref，晶体档案给晶体编号。
    card_type: str
    record_ref: str
    default_section: str
    label: str


class ControlRoomOriginLine(BaseModel):
    key: str
    # 业务日期（YYYY-MM-DD）。
    at: str = ""
    # 这一条是什么（几号炉、哪块晶体、哪家客户的哪类单）。
    action: str
    # 小计按哪一类合（工序、规格、炉型、单据类）。
    group: str
    where: str = ""
    qty: float
    voucher: ControlRoomOriginVoucher | None = None
    object: ControlRoomOriginObject | None = None


class ControlRoomModuleOrigin(BaseModel):
    """大屏一栏大数背后的逐条：和算大数同一个读口，合计＝逐条相加。"""

    key: str
    label: str
    unit: str
    # 读的是哪本账（来源卡算式行）。
    source: str
    total: float
    # 逐条都是一件（一台炉、一块晶体）时为真：来源卡只写件数，不逐行写 1。
    counting: bool = False
    lines: list[ControlRoomOriginLine] = Field(default_factory=list)


class ControlRoomChainStep(BaseModel):
    key: str
    title: str
    value: str
    unit: str = ""
    status: str = "ok"
    route: str


class ControlRoomEvent(BaseModel):
    id: str
    title: str
    summary: str
    time_text: str = ""
    source: str = ""
    tone: str = "neutral"
    route: str = "/messages"
    activity_ref: str | None = None
    business_date: str | None = None
    recorded_at: str | None = None
    recorded_date: str | None = None
    action: str | None = None
    effect_kind: str | None = None
    details: list[dict[str, Any]] = Field(default_factory=list)
    changes: list[dict[str, Any]] = Field(default_factory=list)
    view_target: dict[str, Any] = Field(default_factory=dict)


class ControlRoomTodo(BaseModel):
    key: str
    title: str
    count: int
    severity: str = "warning"
    route: str
    notification_class: str = "dashboard_only"
    subject_refs: list[str] = Field(default_factory=list)
    sample_items: list[dict[str, Any]] = Field(default_factory=list)
    display_summary: str = ""


class ControlRoomInsight(BaseModel):
    key: str
    title: str
    status: str = "ok"
    headline: str
    detail: str = ""
    action: str = ""
    display_summary: str = ""
    route: str


class ControlRoomSource(BaseModel):
    key: str
    label: str
    status: str = "ok"
    detail: str = ""


class ControlRoomAttentionBrief(BaseModel):
    """控制室回包里的关注事项：只带看板要用的标题、状态、建议与绑定键。

    证据、复查计划、Owner 预览等大明细留在 ``ControlRoomResidentObservation``
    （关注事项与工作队列专题接口），控制室回包不再逐条携带。
    """

    item_key: str = ""
    director_advice: dict[str, Any] = Field(default_factory=dict)
    source_identity: dict[str, Any] = Field(default_factory=dict)
    answer_binding: dict[str, Any] = Field(default_factory=dict)
    id: int | None = None
    observation_key: str
    module: str
    category: str
    severity: str = "info"
    status: str = "active"
    lifecycle_status: str = "open"
    lifecycle_label: str = "关注中"
    title: str
    fact_text: str = ""
    detail_text: str = ""
    suggested_action: str = ""
    display_summary: str = ""
    # Watch-tier rows carry the triggering formal anomaly reason (read-time
    # join), so surfaces can explain "什么异常" without the downgrade note.
    anomaly_reason: str = ""
    # Formal anomaly rule type (``cutting_idle`` …) so narrow boards can fold
    # same-cause watch rows into one line.
    anomaly_type: str = ""
    subject_refs: list[str] = Field(default_factory=list)
    attention_recorded_at: str = ""
    attention_source: str = ""
    action_note: str = ""
    can_restore: bool = False
    route: str = "/dashboard/marvis"
    priority_score: int = 0
    feedback_status: str | None = None


class ControlRoomResidentObservation(ControlRoomAttentionBrief):
    subject_items: list[dict[str, Any]] = Field(default_factory=list)
    latest_formal_progress: dict[str, Any] = Field(default_factory=dict)
    user_priority: dict[str, Any] = Field(default_factory=dict)
    module_context: dict[str, Any] = Field(default_factory=dict)
    evidence_refs: list[dict[str, Any]] = Field(default_factory=list)
    evidence_readback_plans: list[dict[str, Any]] = Field(default_factory=list)
    bounded_readback_preview: list[dict[str, Any]] = Field(default_factory=list)
    module_drift: dict[str, Any] = Field(default_factory=dict)
    drift_resolved: bool = False
    drift_remaining: int | None = None
    anomaly_sources: list[dict[str, Any]] = Field(default_factory=list)
    action_preview: dict[str, Any] = Field(default_factory=dict)
    owner_preview: dict[str, Any] = Field(default_factory=dict)
    real_owner_preview: dict[str, Any] = Field(default_factory=dict)
    owner_preview_missing: list[dict[str, Any]] = Field(default_factory=list)
    owner_preview_status: str | None = None
    missing_context: list[dict[str, Any]] = Field(default_factory=list)
    suggested_recheck: dict[str, Any] = Field(default_factory=dict)
    owner_refs: dict[str, Any] = Field(default_factory=dict)


class ControlRoomDirectorSummary(BaseModel):
    data_as_of: str | None = None
    completeness: dict[str, Any] = Field(default_factory=dict)
    category_counts: dict[str, int | None] = Field(default_factory=dict)
    requires_judgment_count: int | None = None
    text: str = ""
    status: str = "pending"
    source: str = "pending"
    generated_at: str | None = None
    expires_at: str | None = None
    stale: bool = False
    model: str | None = None
    prompt_version: str = ""
    primary_observation_key: str | None = None
    attention_items: list[ControlRoomAttentionBrief] = Field(default_factory=list)


class ResidentAiFeedbackIn(BaseModel):
    observation_key: str = ""
    feedback_type: str
    module: str = ""
    note: str = ""
    subject_refs: list[str] = Field(default_factory=list)
    # 页面看到的关注事项来源版本；整条关注事项的反馈必须带上，由反馈 Owner 核对。
    source_hash: str = ""
    close_condition: Literal[
        "next_formal_melting",
        "formal_growth_terminal",
        "formal_processing_completion",
    ] | None = None


class ResidentAiFeedbackOut(BaseModel):
    status: str
    observation_key: str
    feedback_status: str
    observation_status: str = "unmatched"


class ControlRoomBeltRow(BaseModel):
    key: str
    time: str
    text: str
    amount: float | None = None
    route: str


class ControlRoomPin(BaseModel):
    key: str
    tone: Literal["red", "amber"]
    text: str
    route: str
    pinned: bool = False


class ControlRoomNow(BaseModel):
    belt: list[ControlRoomBeltRow] = Field(default_factory=list)
    pins: list[ControlRoomPin] = Field(default_factory=list)
    belt_unknown: bool = False
    pins_unknown: bool = False


class DashboardControlRoom(BaseModel):
    generated_at: str
    business_date: str
    # 底层首页概览快照的生成时间与是否过时（大屏据此提示“已过时”，数字照常显示）。
    overview_generated_at: str | None = None
    overview_stale: bool = False
    title: str = "控制室看板"
    status: str = "ok"
    payload_target_bytes: int = 100000
    payload_bytes: int | None = None
    modules: list[ControlRoomModule] = Field(default_factory=list)
    chain: list[ControlRoomChainStep] = Field(default_factory=list)
    insights: list[ControlRoomInsight] = Field(default_factory=list)
    events: list[ControlRoomEvent] = Field(default_factory=list)
    company_activity: dict[str, Any] | None = None
    now: ControlRoomNow | None = None
    todos: list[ControlRoomTodo] = Field(default_factory=list)
    sources: list[ControlRoomSource] = Field(default_factory=list)
    retained_attention_items: list[ControlRoomAttentionBrief] = Field(default_factory=list)
    director_summary: ControlRoomDirectorSummary = Field(default_factory=ControlRoomDirectorSummary)
    # 大屏“Marvis 今日工作量”：读取消息数、自动登记数、每栏 AI/人工登记数（见 _build_ai_work）。
    ai_work: dict[str, Any] = Field(default_factory=dict)
    # 页面级数字的口径编号（今日读取消息、自动登记、按栏登记、等你定、哨兵）。
    metric_ids: dict[str, str] = Field(default_factory=dict)


class WorkQueueItem(BaseModel):
    """One read-only work-queue entry (work_queue_item.v1)."""

    schema_version: str = "work_queue_item.v1"
    kind: str
    item_key: str
    owner_module_id: str
    source_ref: str
    occurrence_key: str | None = None
    incident_seq: int | None = None
    subject_refs: list[str] = Field(default_factory=list)
    subject_items: list[dict[str, Any]] = Field(default_factory=list)
    subject_count: int = 0
    subject_label: str = ""
    title: str = ""
    layer: str = "business_anomaly"
    presentation_modules: list[str] = Field(default_factory=list)
    attention_subject: dict[str, Any] | None = None
    source_state: str = "open"
    lifecycle_status: str = "open"
    severity: str = "warning"
    priority_score: int = 0
    feedback_status: str = ""
    notification_class: str = "dashboard_only"
    reason: str = ""
    anomaly_type: str = ""
    # 规则清单给的中文名、类、对象（attention-occurrence-governance.md “规则清单与统一分组”）。
    rule_label_zh: str = ""
    family_key: str = ""
    family_label_zh: str = ""
    subject_noun_zh: str = ""
    note: str | None = None
    evidence_refs: list[str] = Field(default_factory=list)
    close_rule: str | dict[str, Any] = ""
    route: str = "/dashboard/marvis"
    source_updated_at: str = ""
    observed_at: str = ""
    human_answer_id: int | None = None
    delivery_fingerprint: str | None = None
    standing_policy_ref: str | None = None
    source_identity: dict[str, Any] = Field(default_factory=dict)
    answer_binding: dict[str, Any] = Field(default_factory=dict)
    execution_progress: list[dict[str, Any]] = Field(default_factory=list)
    retained_context: dict[str, Any] = Field(default_factory=dict)
    category: str = "business_anomaly"
    requires_judgment: bool = False
    # 值班台在这件事上办到哪（这一行的状态，不是另一行）；空表示没有在办或正在等你回答。
    handling_label: str = ""
    # 值班台正在问所有者的那句话（含建议答案）；页面据此画“回答值班台”和建议答案按钮。
    duty_question: dict[str, Any] | None = None
    # 这一行是哪件事的正式身份（消息、邮件、关注、异常发生）；同一身份就是同一件事。
    subject_keys: list[str] = Field(default_factory=list)
    # 每类待办自己的处理（work_item_actions.v1）：网页卡片、总监对话、外部 Agent 看到同一份。
    actions: list[dict[str, Any]] = Field(default_factory=list)


class WorkQueueCompleteness(BaseModel):
    status: str = "ok"
    count: int | None = None
    error: str | None = None
    updated_at: str = ""


class DashboardWorkQueue(BaseModel):
    """Read-only unified work queue shared by Marvis and director advice."""

    schema_version: str = "work_queue.response.v1"
    generated_at: str = ""
    data_as_of: str = ""
    scope: dict[str, Any] = Field(default_factory=dict)
    total: int | None = None
    known_total: int = 0
    category_counts: dict[str, int | None] = Field(default_factory=dict)
    requires_judgment_count: int | None = None
    lookup: dict[str, Any] | None = None
    items: list[WorkQueueItem] = Field(default_factory=list)
    # 唯一展示分组（同类别、同模块、同规则类合一组，件数逐主体），按筛选后的整张清单算。
    groups: list[dict[str, Any]] = Field(default_factory=list)
    completeness: dict[str, WorkQueueCompleteness] = Field(default_factory=dict)
    truncated: bool = False
    truncated_domains: list[str] = Field(default_factory=list)
    counts: dict[str, int | None] = Field(default_factory=dict)
    # 读的是后台算好的快照存量时标注是否过期（生成时间见 generated_at /
    # data_as_of）；现算路径保持默认值。
    snapshot_stale: bool = False


class GrowthOverview(BaseModel):
    """生长车间概览."""
    total_furnaces_active: int = 0
    active_by_type: dict[str, int] = {}
    stage_counts: dict[str, int] = {}


class ProcessingOverview(BaseModel):
    """加工车间概览."""
    today_tasks: int = 0


class DashboardOverview(BaseModel):
    growth: GrowthOverview
    processing: ProcessingOverview
    procurement_month_total: Decimal | None = Decimal("0")
    sales_month_total: Decimal | None = Decimal("0")
    pending_messages: int = 0
    pending_reviews: int = 0
    month_finished_total: int = 0
    month_growth_lifts: dict[str, int] = {}
    month_cutting: dict[str, object] = {}
    month_finished: dict[str, object] = {}
    month_sales_receivable: dict[str, object] = {}
    crystal_inventory: dict[str, object] = {}
    slice_inventory: dict[str, object] = {}
    today_flow: dict[str, object] = {}
    recent_cutting_days: list[dict[str, object]] = []
    recent_sales_days: list[dict[str, object]] = []
    year_to_date: dict[str, object] = {}
    anomaly_summary: dict[str, object] = {}
    overview_generated_at: str | None = None
    overview_stale: bool = False
