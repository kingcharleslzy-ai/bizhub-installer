"""Public source-ingress providers."""

from backend.architecture.platform_module_public import module_is_enabled as _enabled

MODULE_ID = "platform.source_ingress"


def module_is_enabled() -> bool:
    return _enabled(MODULE_ID)


async def collector_job() -> None:
    from .wechat_collector import collector_loop

    await collector_loop(interval_seconds=120)


async def channel_intake_job() -> None:
    """通用收件渠道工种：原生收信、企微、飞书、钉钉，按配置各自守护（channel_intake.py）。"""
    from .channel_intake import channel_intake_loop

    await channel_intake_loop()


def enabled_intake_channels() -> list[str]:
    from .channel_intake import enabled_channels

    return enabled_channels()


def intake_channel_status() -> list[dict]:
    """四个收件渠道的只读状态（未配置已禁用 / 已授权就绪 / 异常与上次成功时间）。"""
    from .channel_intake import channel_status

    return channel_status()


def document_catalog_contribution():
    """同一原图即同一张单据：消息原图的身份由本模块交给单据目录
    （``document.catalog.platform.source_ingress``）。"""
    from backend.kernel.runtime.public import DocumentCatalogContribution

    from .message_media_identity_service import message_image_identity_tokens

    return DocumentCatalogContribution(module_id=MODULE_ID, source_identity_tokens=message_image_identity_tokens)


# 平台邮件渠道：收信导入、正文清洗、方向判断、工作台、展示读模型框架。名字 -> 所在文件。
_MAIL_EXPORTS = {
    **dict.fromkeys((
        "MailSemanticAgentError", "build_mail_source_manifest", "count_pending_mail_agent_messages",
        "mail_reader_knowledge", "mail_agent_consumer_loop", "run_mail_agent_once",
    ), "mail_agent_service"),
    "build_mail_presentation": "mail_document_presentation",
    "submit_mail_workbench_review": "mail_review_service",
    **dict.fromkeys((
        "build_mail_evidence_manifest", "mail_evidence_peer_ids", "mail_received_order",
    ), "mail_source_evidence"),
    **dict.fromkeys((
        "load_mail_link_views", "mail_links_for", "mail_communication_key", "mail_communication_targets",
        "read_mail_communication", "read_mail_communications",
    ), "mail_communications"),
    **dict.fromkeys((
        "MailChannelProfile", "MailDirectionParams", "MailEvidenceKeywords", "classify_mail_direction",
        "mail_channel_profile", "mail_direction", "outgoing_self_sql", "require_mail_channel_profile",
    ), "mail_channel_profile"),
    **dict.fromkeys((
        "OUTGOING_INVOICE_OWNER_NOT_APPLIED", "OUTGOING_INVOICE_SILENT_PROCESSING",
        "OUTGOING_NON_INVOICE_SILENT_ARCHIVE", "apply_outgoing_mail_admission",
        "is_formal_outgoing_invoice_candidate", "mail_evidence_kinds", "mail_source_admission",
    ), "mail_admission"),
    **dict.fromkeys((
        "json_file_status", "latest_datetime", "latest_file_time", "mail_pending_count", "mail_sync_summary",
        "mail_thread_message_ids", "message_mail_channel", "open_communication_followups",
        "open_mail_review_rows", "read_mail_messages", "read_mail_reviews", "report_file_status",
        "settle_mail_review", "requeue_mail_with_hint", "mail_owner_hints", "mail_rereading",
    ), "mail_channel"),
    **dict.fromkeys(("body_text_from_html", "mail_display_body_text", "normalize_mail_display_text"), "mail_text_service"),
    **dict.fromkeys((
        "ACTION_REVIEW_STATUSES", "INFO_REVIEW_STATUSES", "OPEN_REVIEW_STATUSES", "TERMINAL_REVIEW_STATUSES",
        "count_mail_workbench_conversations", "get_mail_workbench_message_detail",
        "import_mail_workbench_from_report", "import_raw_mail_bundle_from_report",
        "list_mail_workbench_messages", "reconcile_raw_mail_attachment_duplicates", "search_mail_evidence",
        "summarize_mail_workbench_pending", "record_mail_communication_review",
    ), "mail_workbench_service"),
    **dict.fromkeys((
        "FAILURE_AGENT_STATUSES", "MISSING_DISPLAY_VALUES", "_clean_text", "_compact_template",
        "_dedupe_labels", "_field", "_first_display_text", "_first_items", "_first_text", "_first_value",
        "_is_display_value", "_json_dict", "_json_list", "_nested", "_number_text", "_other_template",
        "_pending_business_review_reason_zh", "_presentation_sources", "_sanitize_persisted_display",
        "_split_display_fields", "_technical_payload", "_template_field_value", "_unique_item_value",
        "_visible_columns", "mail_persisted_presentation_payload", "refresh_mail_presentation",
        "refresh_mail_presentation_safely", "upsert_mail_presentations",
    ), "mail_presentation"),
}


def __getattr__(name: str):
    if name == "message_store":
        # 消息口（群消息记在 ERPNext 往来记录上）：别的模块经这个对外入口取；读单平台层、关注层、
        # 证据层（本模块依赖它们）经组合能力取用。
        from . import message_store

        return message_store
    if name in {"SourceMessage", "MessageStoreUnavailable"}:
        from . import message_store

        return getattr(message_store, name)
    if name == "mail_store":
        # 邮件口（邮件记在 ERPNext 往来记录上）：别的模块经这个对外入口取；本模块依赖的下一层经组合能力取用。
        from . import mail_store

        return mail_store
    if name in {"MailRecord", "MailAttachmentRecord", "MailStoreUnavailable"}:
        from . import mail_store

        return getattr(mail_store, name)
    if name == "private_qa_doc":
        # 私聊问题记成往来记录的写法（存档收件和运维补老推送记录共用一种）。
        from .wecom_archive_receiver import private_qa_doc

        return private_qa_doc
    if name == "compact_source_record_link":
        from .workbench_policy import compact_source_record_link

        return compact_source_record_link
    if name == "inspect_message_image_metadata":
        from .message_media_identity_service import inspect_message_image_metadata

        return inspect_message_image_metadata
    if name in {"wechat_router", "wechat_image_router"}:
        from backend.routers.wechat import image_router as wechat_image_router, router as wechat_router

        return wechat_router if name == "wechat_router" else wechat_image_router
    if name == "wecom_archive_router":
        from .wecom_archive_router import router as wecom_archive_router

        return wecom_archive_router
    if name in {
        "WorktoolBridgeClient",
        "WorktoolBridgeError",
        "execution_result_success_for_title",
        "send_worktool_text_to_recipient",
        "worktool_recipient_is_policy_allowed",
        "worktool_title_is_wechat_target",
    }:
        from . import worktool_bridge_client as _worktool_bridge_client

        return getattr(_worktool_bridge_client, name)
    if name == "message_image_identity_tokens":
        from .message_media_identity_service import message_image_identity_tokens as _tokens

        return _tokens
    if name in {
        "DraftKindContext",
        "DraftKindRule",
        "HeadlineSource",
        "MailMessageRead",
        "MailReviewRead",
        "MessageMailChannel",
        "ReviewEditorContext",
        "ReviewEditorRule",
        "WorkbenchContribution",
        "WorkbenchPolicy",
        "WorkbenchRecordFetchContext",
        "WorkbenchRecordSource",
        "WorkbenchSectionHelpers",
        "WorkbenchSectionRenderer",
        "WorkbenchSliceContext",
        "assemble_workbench_policy",
        "reset_workbench_policy_cache",
        "workbench_policy",
    }:
        from . import workbench_policy as _workbench_policy

        return getattr(_workbench_policy, name)
    if name in {
        "PRESENTATION_SCHEMA_VERSION",
        "load_business_message_presentations",
        "persisted_presentation_payload",
        "presentation_summary",
        "MessagePresentation",
    }:
        from . import business_message_presentations as _presentations

        return getattr(_presentations, name)
    if name in _MAIL_EXPORTS:
        from importlib import import_module

        return getattr(import_module(f"{__name__.rsplit('.', 1)[0]}.{_MAIL_EXPORTS[name]}"), name)
    if name in {"mail_workbench_router", "mail_workbench_image_router"}:
        from .mail_workbench_router import image_router as mail_workbench_image_router, router as mail_workbench_router

        return mail_workbench_router if name == "mail_workbench_router" else mail_workbench_image_router
    if name in {
        "IngressPolicy",
        "IngressPolicyContribution",
        "assemble_ingress_policy",
        "ingress_policy",
        "reset_ingress_policy_cache",
    }:
        from . import ingress_policy as _ingress_policy

        return getattr(_ingress_policy, name)
    if name in {
        "AGENT_IMAGE_READ_HUMAN_TEXT",
        "AGENT_IMAGE_READ_TEXT",
        "count_workbench_messages_by_group",
        "WorkbenchEntryRelayError",
        "refresh_wechat_presentations_for_sources_safely",
        "relay_owner_workbench_entry",
        "run_owner_workbench_entry_relay",
        "upsert_wechat_presentations",
        "workbench_evidence_messages_for_review",
    }:
        # ``upsert_wechat_presentations`` is the declared provider of
        # ``ingress.presentation_projection.platform.source_ingress``: the
        # Agent-runtime Owner resolves that read-model refresh through the
        # Profile Registry instead of importing the ingress shell.
        from . import wechat_workbench_service as _wechat_workbench_service

        return getattr(_wechat_workbench_service, name)
    if name in {"wechat_group_message_search", "wechat_message_detail"}:
        from . import wechat_message_facts as _wechat_message_facts

        return getattr(_wechat_message_facts, name)
    if name == "_is_daily_report_request":
        from . import wecom_supervisor_bot_service as _wecom_supervisor_bot_service

        return getattr(_wecom_supervisor_bot_service, name)
    raise AttributeError(name)


def job_factory() -> None:
    return None


def registered_tool_ids() -> tuple[str, ...]:
    """This module's MCP tool ids, read from its own manifest in the Runtime Registry."""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().module_mcp_tool_ids(MODULE_ID)


__all__ = [
    *sorted(_MAIL_EXPORTS),
    "message_store",
    "private_qa_doc",
    "mail_workbench_image_router",
    "mail_workbench_router",
    "document_catalog_contribution",
    "compact_source_record_link",
    "inspect_message_image_metadata",
    "MODULE_ID",
    "IngressPolicy",
    "IngressPolicyContribution",
    "assemble_ingress_policy",
    "ingress_policy",
    "reset_ingress_policy_cache",
    "DraftKindContext",
    "DraftKindRule",
    "HeadlineSource",
    "MailMessageRead",
    "MailReviewRead",
    "MessageMailChannel",
    "ReviewEditorContext",
    "ReviewEditorRule",
    "WorkbenchContribution",
    "WorkbenchPolicy",
    "WorkbenchRecordFetchContext",
    "WorkbenchRecordSource",
    "WorkbenchSectionHelpers",
    "WorkbenchSectionRenderer",
    "WorkbenchSliceContext",
    "assemble_workbench_policy",
    "reset_workbench_policy_cache",
    "workbench_policy",
    "WorktoolBridgeClient",
    "WorktoolBridgeError",
    "_is_daily_report_request",
    "worktool_recipient_is_policy_allowed",
    "collector_job",
    "channel_intake_job",
    "enabled_intake_channels",
    "intake_channel_status",
    "execution_result_success_for_title",
    "send_worktool_text_to_recipient",
    "worktool_title_is_wechat_target",
    "message_image_identity_tokens",
    "load_business_message_presentations",
    "PRESENTATION_SCHEMA_VERSION",
    "persisted_presentation_payload",
    "presentation_summary",
    "MessagePresentation",
    "AGENT_IMAGE_READ_HUMAN_TEXT",
    "AGENT_IMAGE_READ_TEXT",
    "count_workbench_messages_by_group",
    "WorkbenchEntryRelayError",
    "refresh_wechat_presentations_for_sources_safely",
    "relay_owner_workbench_entry",
    "run_owner_workbench_entry_relay",
    "upsert_wechat_presentations",
    "workbench_evidence_messages_for_review",
    "module_is_enabled",
    "wechat_image_router",
    "wechat_router",
    "wecom_archive_router",
    "mail_store",
    "MailRecord",
    "MailAttachmentRecord",
    "MailStoreUnavailable",
]


# Read-only symbols resolvable through "platform.source_ingress.read"; append on demand, writer functions never enter.
__read_api__: tuple[str, ...] = ()
