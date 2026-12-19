"""Shared direction contract for formal Mail projections and Agents."""

from __future__ import annotations

import re
from typing import Any

from backend.kernel.runtime.public import customer_po_number_pattern

from .mail_channel_profile import MailEvidenceKeywords, mail_direction, require_mail_channel_profile


OUTGOING_INVOICE_SILENT_PROCESSING = "outgoing_invoice_silent_processing"
OUTGOING_INVOICE_OWNER_NOT_APPLIED = "outgoing_invoice_owner_not_applied"
OUTGOING_NON_INVOICE_SILENT_ARCHIVE = "outgoing_non_invoice_silent_archive"

# 邮件证据种类的唯一关键词表（G11）由企业的邮件渠道参数给：候选打标与发出发票准入共用一份。
# PO 号走 identifier grammar 的客户号 pattern，但要求左侧无数字/字母：
# find_customer_po_numbers 的免标签匹配会命中长数字串的后缀和运单号，回测证明在
# 主题/文件名自由文本上误报。发票号 grammar（find_invoice_numbers）同样
# 会把编号、uuid、截屏日期等折叠加长后当成发票号，故发票证据仍以
# 关键词 + 发票附件类型 + 附件名标记为准。
MEDIA_ATTACHMENT_FILE_RE = re.compile(r"\.(pdf|png|jpe?g|webp|bmp)(?:$|\s)", re.I)
_PO_NUMBER_RE: re.Pattern[str] | None = None


def _keywords() -> MailEvidenceKeywords:
    return require_mail_channel_profile().evidence_keywords


def _po_number_re() -> re.Pattern[str]:
    global _PO_NUMBER_RE
    if _PO_NUMBER_RE is None:
        _PO_NUMBER_RE = re.compile(
            rf"(?<![0-9A-Za-z]){customer_po_number_pattern()}(?![0-9])",
            re.IGNORECASE,
        )
    return _PO_NUMBER_RE


def mail_evidence_kinds(
    *,
    text: Any,
    evidence_types: Any = (),
) -> frozenset[str]:
    """One shared evidence-kind judgement for candidate typing and admission.

    Kinds: ``customer_statement`` / ``po_order`` / ``invoice`` /
    ``quality_reject``.  Keyword hits and the grammar-recognized customer PO
    number are the same evidence; the caller keeps its own priority.
    """

    raw = str(text or "")
    lowered = raw.lower()
    normalized_evidence_types = {
        str(value or "").strip().lower() for value in evidence_types
    }
    keywords = _keywords()
    kinds: set[str] = set()
    if any(word in lowered for word in keywords.statement_text):
        kinds.add("customer_statement")
    if keywords.po_order_text in lowered or _po_number_re().search(raw):
        kinds.add("po_order")
    if (
        any(word in lowered for word in keywords.invoice_text)
        or keywords.invoice_attachment_evidence_type in normalized_evidence_types
    ):
        kinds.add("invoice")
    if any(word in lowered for word in keywords.quality_reject_text):
        kinds.add("quality_reject")
    return frozenset(kinds)


def is_formal_outgoing_invoice_candidate(
    *,
    direction: str,
    subject: Any,
    attachment_names: Any,
    evidence_types: set[str] | frozenset[str],
    content_types: set[str] | frozenset[str],
) -> bool:
    """Admit only an own-sent invoice package to the Business Agent."""

    if direction != "outgoing_self":
        return False
    attachment_text = str(attachment_names or "").lower()
    normalized_evidence_types = {
        str(value or "").strip().lower() for value in evidence_types
    }
    normalized_content_types = {
        str(value or "").strip().lower() for value in content_types
    }
    subject_kinds = mail_evidence_kinds(
        text=subject,
        evidence_types=normalized_evidence_types,
    )
    attachment_kinds = mail_evidence_kinds(
        text=attachment_names,
        evidence_types=normalized_evidence_types,
    )
    keywords = _keywords()
    markers = keywords.invoice_attachment_text_markers
    has_invoice_subject = "invoice" in subject_kinds
    has_invoice_file = (
        "invoice" in attachment_kinds
        or markers[0] in attachment_text
        or markers[1] in attachment_text
    )
    has_media = (
        "application/pdf" in normalized_content_types
        or any(value.startswith("image/") for value in normalized_content_types)
        or MEDIA_ATTACHMENT_FILE_RE.search(attachment_text) is not None
    )
    return bool(
        has_media
        and (
            has_invoice_subject
            or keywords.invoice_attachment_evidence_type in normalized_evidence_types
            or markers[0] in attachment_text
        )
        and has_invoice_file
    )


def mail_source_admission(
    message: Any,
    *,
    attachment_names: tuple[str, ...] = (),
    evidence_types: tuple[str, ...] = (),
    content_types: tuple[str, ...] = (),
) -> str:
    """Return the source-admission class without creating business facts."""

    direction, _ = mail_direction(message)
    if direction != "outgoing_self":
        return direction
    message_state = getattr(message, "__dict__", {})
    attachments = list(message_state.get("attachments") or [])
    names = [
        *(str(getattr(item, "attachment_name", "") or "") for item in attachments),
        *(str(value or "") for value in attachment_names),
    ]
    types = {
        *(str(getattr(item, "evidence_type", "") or "") for item in attachments),
        *(str(value or "") for value in evidence_types),
    }
    media_types = {
        *(str(getattr(item, "content_type", "") or "") for item in attachments),
        *(str(value or "") for value in content_types),
    }
    if is_formal_outgoing_invoice_candidate(
        direction=direction,
        subject=getattr(message, "subject", None),
        attachment_names="\n".join(names),
        evidence_types=types,
        content_types=media_types,
    ):
        return "outgoing_invoice"
    return "outgoing_non_invoice"


def apply_outgoing_mail_admission(
    message: Any,
    *,
    attachment_names: tuple[str, ...] = (),
    evidence_types: tuple[str, ...] = (),
    content_types: tuple[str, ...] = (),
) -> str:
    """Project own-sent mail into a silent archive or silent invoice pipeline."""

    admission = mail_source_admission(
        message,
        attachment_names=attachment_names,
        evidence_types=evidence_types,
        content_types=content_types,
    )
    if admission == "outgoing_non_invoice":
        message.status = "skipped"
        message.agent_status = "success"
        message.agent_classification = "business_note"
        message.agent_summary = "我方非发票邮件仅保留原始证据，不进入业务 Agent 或人工待读"
        message.agent_suggestion_json = None
        if str(getattr(message, "review_status", "") or "") not in {
            "approved",
            "applied",
            "rejected",
        }:
            message.review_status = "skipped"
            message.review_reason = OUTGOING_NON_INVOICE_SILENT_ARCHIVE
        message.action_hint = None
    elif admission == "outgoing_invoice":
        agent_status = str(getattr(message, "agent_status", "") or "not_run")
        review_status = str(getattr(message, "review_status", "") or "needs_review")
        review_reason = str(getattr(message, "review_reason", "") or "")
        if review_reason == OUTGOING_NON_INVOICE_SILENT_ARCHIVE:
            message.agent_status = "not_run"
            message.agent_classification = None
            message.agent_summary = None
            message.agent_suggestion_json = None
            agent_status = "not_run"
        if agent_status in {"", "not_run"} and review_status not in {
            "approved",
            "applied",
            "rejected",
        }:
            message.status = "pending"
            message.review_status = "skipped"
            message.review_reason = OUTGOING_INVOICE_SILENT_PROCESSING
            message.action_hint = None
    return admission
