"""一个企业交给平台邮件渠道的参数：谁是对方、谁是我方、报告目录、文件名、分类名和几处挂接。

收信导入、正文清洗、方向判断、工作台列表详情计数、展示读模型的读写都是平台的通用能力；
企业只交这一份参数（经 ``ingress.workbench.<module_id>`` 的 ``mail_channel_profile``）。
没有企业交参数时，本企业没有邮件功能。
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Callable


@dataclass(frozen=True)
class MailDirectionParams:
    """按发件人和文件夹判定来件、我方发件的参数。"""

    counterparty_email_tokens: tuple[str, ...]
    own_email_tokens: tuple[str, ...]
    sent_folder_tokens: tuple[str, ...]
    # 对方来件在页面上的叫法；我方发件、相关邮件的叫法是通用的。
    counterparty_label: str = "对方来件"


@dataclass(frozen=True)
class MailEvidenceKeywords:
    """邮件证据种类的关键词表：候选打标与我方发票邮件准入共用一份。"""

    invoice_text: tuple[str, ...]
    statement_text: tuple[str, ...]
    quality_reject_text: tuple[str, ...]
    po_order_text: str
    invoice_attachment_evidence_type: str
    invoice_attachment_text_markers: tuple[str, ...]


@dataclass(frozen=True)
class MailChannelProfile:
    """一个企业的邮件渠道参数与挂接。"""

    module_id: str
    # 模块停用时拒绝；由交参数的企业模块实现。
    require_enabled: Callable[[], None]
    customer_key: str
    workflow_key: str
    # 报告目录（同步流水线把原始邮件包传到这里）和其中的文件名。
    report_dir: Callable[[], Any]
    raw_messages_csv: str
    raw_attachments_csv: str
    raw_bundle_json: str
    artifact_root: str
    # 已落库数据里的标识，换企业可以不同，现有数据不改。
    synthetic_message_id_prefix: str
    sync_source: str
    raw_candidate_review_reason: str
    agent_action_hint: str
    status_projection_consumer: str
    source_scope_prefix: str
    model_config: Callable[[], Any]
    sync_applied_invoices: Callable[..., Any]
    agent_timeout_seconds: Callable[[], float]
    consumer_interval_seconds: Callable[[], int]
    semantic_role: str
    agent_runner: str
    sync_batch_pattern: str
    direction: MailDirectionParams
    evidence_keywords: MailEvidenceKeywords
    # 待回复跟踪参数（platform.agent_attention 的 MailReplyTracking）。
    reply_tracking: Any
    # 这些分类的会话再按“日期 + 主题”拆组。
    thread_split_classifications: tuple[str, ...]
    class_labels: Any
    reply_required_label: str
    sync_frequency_label: str
    # 报告目录同步情况（企业自己的文件清单）：report_sync_summary(*, latest_raw_synced_at) -> dict。
    report_sync_summary: Callable[..., dict[str, Any]]
    # 展示模板由企业给：build_presentation(message, *, canonical_payload=None, persisted=None,
    # related_entities=None) -> dict；load_presentation_related_entities(db, *, messages) -> {id: dict}。
    build_presentation: Callable[..., dict[str, Any]]
    load_presentation_related_entities: Callable[..., Any]
    # 审核后入账由企业的邮件审核负责方做：submit_review(db, *, message_id, review_status, ...)。
    submit_review: Callable[..., Any]


def mail_channel_profile() -> MailChannelProfile | None:
    from .workbench_policy import workbench_policy

    return workbench_policy().mail_channel_profile


def mail_channel_profile_for(registry: Any) -> MailChannelProfile | None:
    """这份登记表对应的邮件渠道参数；就是已装载的那份时用缓存。"""
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    from .workbench_policy import assemble_workbench_policy, workbench_policy

    try:
        installed = installed_agent_host().registry
    except RuntimeError:
        installed = None
    if installed is registry:
        return workbench_policy().mail_channel_profile
    return assemble_workbench_policy(registry).mail_channel_profile


def require_mail_channel_profile() -> MailChannelProfile:
    profile = mail_channel_profile()
    if profile is None:
        # 没有企业模块交邮件渠道参数（没开邮件，或那个模块停用了）：碰库之前就拒绝。
        from backend.architecture.enterprise_operations_public import PrivateOperationsModuleDisabledError

        raise PrivateOperationsModuleDisabledError("mail_channel", "mail_channel_not_configured")
    return profile


def classify_mail_direction(
    params: MailDirectionParams,
    *,
    from_email: Any,
    folder: Any,
) -> tuple[str, str]:
    email = str(from_email or "").strip().casefold()
    folder_text = str(folder or "").strip().casefold()
    if any(token in email for token in params.counterparty_email_tokens):
        return "incoming_customer", params.counterparty_label
    if any(token in email for token in params.own_email_tokens) or any(
        token in folder_text for token in params.sent_folder_tokens
    ):
        return "outgoing_self", "我方发件"
    return "related_unknown", "相关邮件"


def mail_direction(message: Any, *, params: MailDirectionParams | None = None) -> tuple[str, str]:
    return classify_mail_direction(
        params or require_mail_channel_profile().direction,
        from_email=getattr(message, "from_email", None),
        folder=getattr(message, "folder", None),
    )


def outgoing_self_sql(params: MailDirectionParams, alias: str = "m") -> str:
    # 参数是代码里的常量（不含引号），直接拼进只读 SQL。
    email = f"lower(coalesce({alias}.from_email, ''))"
    folder = f"lower(coalesce({alias}.folder, ''))"
    not_counterparty = " and ".join(f"{email} not like '%{token}%'" for token in params.counterparty_email_tokens)
    own = " or ".join(
        [f"{email} like '%{token}%'" for token in params.own_email_tokens]
        + [f"{folder} like '%{token}%'" for token in params.sent_folder_tokens]
    )
    return f"({not_counterparty} and ({own}))"
