from __future__ import annotations

import csv
import hashlib
import json
import re
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.timeutils import utc_now
from backend.modules.platform.agent_attention.public import mail_reply_required_ids
from backend.modules.platform.agent_runtime.public import (
    TECHNICAL_FAILURE_PROCESSING_STATUSES,
    build_mail_status_projection,
    decisions_for_source_object,
    latest_owner_payload,
    latest_source_technical_failures,
)
from .business_message_presentations import (
    MessagePresentation,
    load_business_message_presentations,
    presentation_summary,
)
from .mail_communications import load_mail_link_views, mail_links_for
from .mail_presentation import persisted_presentation_payload
from .mail_text_service import (
    mail_display_body_text,
    normalize_mail_display_text,
)
from .mail_admission import apply_outgoing_mail_admission
from .mail_channel_profile import MailChannelProfile, mail_direction, require_mail_channel_profile
from backend.modules.platform.evidence.public import find_mail_attachment_files, resolve_mail_attachment_path
from . import mail_store
from .mail_store import MailAttachmentRecord, MailRecord
from backend.modules.platform.agent_runtime.public import review_todo_store

csv.field_size_limit(min(sys.maxsize, 50 * 1024 * 1024))

ACTION_REVIEW_STATUSES = {"pending", "needs_review", "failed"}
INFO_REVIEW_STATUSES = {"agent_processed"}
OPEN_REVIEW_STATUSES = ACTION_REVIEW_STATUSES | INFO_REVIEW_STATUSES
TERMINAL_REVIEW_STATUSES = {"approved", "applied", "skipped", "rejected"}
# 沟通关闭保留已定案的业务审核结果。
DECIDED_BUSINESS_REVIEW_STATUSES = {"approved", "applied", "rejected"}


async def record_mail_communication_review(
    *,
    message: MailRecord,
    review_status: str,
    decision_type: str | None,
    final_data_json: str | None,
    reviewer: str,
    notes: str | None,
) -> review_todo_store.MailReview:
    """Record reply/read workflow only; never mutate business links."""

    if str(message.review_status or "") in DECIDED_BUSINESS_REVIEW_STATUSES:
        # 沟通关闭只清待回复：已定案的业务审核状态原样保留，
        # 消息状态改变，已经挂接的业务事实仍按原审核结果展示。
        message.status = "done"
    else:
        message.review_status = review_status
        message.status = (
            "done"
            if review_status in TERMINAL_REVIEW_STATUSES
            else review_status
        )
    if decision_type:
        message.agent_classification = decision_type
    return await review_todo_store.insert_review(review_todo_store.MailReview(
        mail_message_id=message.id,
        decision_status=review_status,
        decision_type=(decision_type or message.agent_classification),
        reviewer=reviewer,
        source="communication",
        final_data_json=final_data_json,
        notes=notes,
        reviewed_at=utc_now(),
    ))


def _profile() -> MailChannelProfile:
    return require_mail_channel_profile()


def _report_dir(path: str | Path | None = None) -> Path:
    return Path(path or _profile().report_dir())


def _read_csv(path: Path) -> list[dict[str, str]]:
    if not path.exists() or path.stat().st_size == 0:
        return []
    with path.open("r", encoding="utf-8-sig", newline="") as handle:
        return [dict(row) for row in csv.DictReader(handle)]


def _parse_int(value: Any) -> int | None:
    try:
        text = str(value or "").strip()
        return int(float(text)) if text else None
    except (TypeError, ValueError):
        return None


def _parse_dt(value: Any) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is not None:
        return parsed.astimezone(timezone.utc).replace(tzinfo=None)
    return parsed


def _stable_external_message_id(row: dict[str, Any]) -> str:
    message_id = str(row.get("message_id") or "").strip()
    if message_id:
        return message_id
    digest = hashlib.sha1(
        "|".join(
            [
                str(row.get("received") or ""),
                str(row.get("from_email") or ""),
                str(row.get("subject") or ""),
            ]
        ).encode("utf-8")
    ).hexdigest()
    return f"{_profile().synthetic_message_id_prefix}{digest}"


_QUOTED_HEADER_RE = re.compile(
    r"(?im)^\s*(?:发件人|发送时间|收件人|抄送|主题|from|sent|to|cc|subject)\s*[:：]"
)
_ORIGINAL_MESSAGE_RE = re.compile(
    r"(?im)^\s*(?:[-]+\s*original message\s*[-]+|[-]+\s*原始邮件\s*[-]+|原始邮件|转发邮件|begin forwarded message)"
)
_SIGNATURE_RE = re.compile(
    r"(?im)^\s*(?:best regards|kind regards|warm regards|regards|thanks(?: and regards)?|"
    r"many thanks|此致|祝好|顺祝商祺|谢谢(?:[！!。.]|$))(?:\s*[,，:]?\s*)$"
)
_LEADING_BANNER_RE = re.compile(
    r"(?i)^(?:\[?external(?:\s+email)?\]?|external sender|"
    r"caution\s*[:：].*|warning\s*[:：].*|"
    r"注意\s*[:：].*(?:外部|邮件)|温馨提示\s*[:：].*(?:外部|邮件))$"
)
_FOOTER_NOTICE_RE = re.compile(
    r"(?im)^\s*(?:confidentiality notice|confidential notice|privacy notice|"
    r"this (?:e-?mail|message) and (?:any )?(?:attachments?|files?)|"
    r"the information contained in this (?:e-?mail|message)|"
    r"免责声明|保密声明|本(?:封)?邮件及其附件|本电子邮件及其附件|"
    r"本邮件所包含的信息|请考虑环境.*(?:打印|print))"
)
_CONTACT_FOOTER_RE = re.compile(
    r"(?i)(?:\b(?:tel|telephone|phone|mobile|fax|e-?mail|website)\b|"
    r"电话|手机|传真|邮箱|网址|www\.|https?://|\+?86[-\s])"
)


def _strip_leading_mail_banner(text: str) -> str:
    lines = str(text or "").splitlines()
    while lines and not lines[0].strip():
        lines.pop(0)
    if not lines or not _LEADING_BANNER_RE.match(lines[0].strip()):
        return "\n".join(lines).strip()
    lines.pop(0)
    # External-mail warnings are commonly one short block followed by a blank line.
    while lines and not lines[0].strip():
        lines.pop(0)
    return "\n".join(lines).strip()


def _trim_contact_footer(text: str) -> str:
    blocks = [item.strip() for item in re.split(r"\n\s*\n", text) if item.strip()]
    if len(blocks) < 2:
        return text.strip()
    tail = blocks[-1]
    tail_lines = [line for line in tail.splitlines() if line.strip()]
    if len(tail_lines) > 10:
        return text.strip()
    contact_hits = len(_CONTACT_FOOTER_RE.findall(tail))
    company_hint = bool(re.search(r"(?i)(?:\b(?:co\.?|ltd\.?|inc\.?|corp\.?|company)\b|公司|集团|有限)", tail))
    if contact_hits >= 2 or (contact_hits >= 1 and company_hint):
        return "\n\n".join(blocks[:-1]).strip()
    return text.strip()


def _trim_reply_signature(text: str) -> str:
    stripped = str(text or "").strip()
    if not stripped:
        return ""
    stripped = _strip_leading_mail_banner(stripped)
    footer_notice = _FOOTER_NOTICE_RE.search(stripped)
    if footer_notice and len(stripped[: footer_notice.start()].strip()) >= 2:
        stripped = stripped[: footer_notice.start()].strip()
    match = _SIGNATURE_RE.search(stripped)
    if match and len(stripped[: match.start()].strip()) >= 2:
        stripped = stripped[: match.start()].strip()
    return _trim_contact_footer(stripped)


def _split_latest_reply_text(text: str) -> tuple[str, str]:
    normalized = normalize_mail_display_text(text)
    if not normalized:
        return "", ""
    lines = normalized.splitlines()
    cut_index: int | None = None
    for index, line in enumerate(lines):
        if _ORIGINAL_MESSAGE_RE.search(line):
            cut_index = index
            break
        if not _QUOTED_HEADER_RE.search(line):
            continue
        nearby = "\n".join(lines[index : index + 8])
        if len(_QUOTED_HEADER_RE.findall(nearby)) >= 2:
            cut_index = index
            break
    if cut_index is None:
        return _trim_reply_signature(normalized), ""
    current = _trim_reply_signature("\n".join(lines[:cut_index]))
    history = "\n".join(lines[cut_index:]).strip()
    return current, history


def _mail_reply_context(message: MailRecord) -> dict[str, Any]:
    full_text = mail_display_body_text(message)
    current_reply, thread_context = _split_latest_reply_text(full_text)
    if not current_reply and full_text:
        current_reply = full_text[:3000].strip()
    return {
        "current_reply_text": current_reply[:4000],
        "thread_context_text": thread_context[:8000],
        "has_thread_history": bool(thread_context.strip()),
        "full_text_length": len(full_text),
    }


def _mail_sender_display(message: MailRecord) -> str:
    name = str(message.from_name or "").strip()
    email = str(message.from_email or "").strip()
    if name and email and name.lower() != email.lower():
        return f"{name} <{email}>"
    return name or email or "未知发件人"


def _mail_direction(message: MailRecord) -> tuple[str, str]:
    return mail_direction(message)


def _canonical_agent_classification(value: str | None) -> str:
    text = str(value or "").strip()
    if text == "statement_confirmation":
        return "customer_statement"
    return text


def _json_display_dict(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        parsed = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return parsed if isinstance(parsed, dict) else {}


def _load_raw_attachment_rows(report_dir: Path) -> dict[str, list[dict[str, str]]]:
    rows = _read_csv(report_dir / _profile().raw_attachments_csv)
    output: dict[str, list[dict[str, str]]] = {}
    for row in rows:
        message_id = str(row.get("message_id") or "").strip()
        if not message_id:
            continue
        output.setdefault(message_id, []).append(row)
    return output


def _raw_sync_batch_id(report_dir: Path, rows: list[dict[str, str]]) -> str:
    for row in rows:
        value = str(row.get("sync_batch_id") or "").strip()
        if value:
            return value
    bundle_path = report_dir / _profile().raw_bundle_json
    try:
        bundle = json.loads(bundle_path.read_text(encoding="utf-8")) if bundle_path.exists() else {}
        summary = bundle.get("summary") if isinstance(bundle.get("summary"), dict) else {}
        value = str(summary.get("sync_batch_id") or "").strip()
        if value:
            return value
    except (OSError, json.JSONDecodeError):
        pass
    raw_path = report_dir / _profile().raw_messages_csv
    source = str(raw_path.stat().st_mtime if raw_path.exists() else utc_now())
    return hashlib.sha1(source.encode("ascii", errors="ignore")).hexdigest()[:16]


def _report_artifact_path(report_dir: Path, raw_path: str | None) -> str:
    raw = str(raw_path or "").strip()
    if not raw:
        return ""
    path = Path(raw)
    if path.exists():
        return str(path)
    parts = path.parts
    artifact_root = _profile().artifact_root
    if artifact_root in parts:
        marker_index = parts.index(artifact_root)
        return str(report_dir.joinpath(*parts[marker_index:]))
    if not path.is_absolute():
        return str(report_dir / path)
    return raw


def _non_empty_text(value: Any) -> str:
    return str(value or "").strip()


def _find_existing_raw_mail_attachment(
    attachments: list[MailAttachmentRecord],
    *,
    external_attachment_id: str,
    attachment_name: str,
    sha256: str,
    artifact_path: str,
    source_saved_path: str,
) -> MailAttachmentRecord | None:
    """Match a raw attachment without allowing blank legacy fields to duplicate it."""

    def matches(item: MailAttachmentRecord) -> bool:
        return bool(
            (external_attachment_id and item.external_attachment_id == external_attachment_id)
            or (artifact_path and item.artifact_path == artifact_path)
            or (source_saved_path and item.source_saved_path == source_saved_path)
            or (sha256 and item.sha256 == sha256)
            or (attachment_name and item.attachment_name == attachment_name)
        )

    if not any((external_attachment_id, artifact_path, source_saved_path, sha256, attachment_name)):
        return None
    candidates = [item for item in attachments if matches(item)]
    if not candidates:
        return None

    exact_external_id = [
        item
        for item in candidates
        if external_attachment_id
        and _non_empty_text(item.external_attachment_id) == external_attachment_id
    ]
    if exact_external_id:
        return min(exact_external_id, key=lambda item: item.id)

    # 已知不同的外部附件 ID 是必须分行的强事实：把这些兄弟行从候选剔除，
    # 但不能因它们的存在放弃匹配——空 ID 的 legacy 行仍可走路径/SHA/同名
    # 兜底补身份，否则会产生重复附件行。
    matchable = candidates
    if external_attachment_id:
        matchable = [
            item
            for item in candidates
            if not _non_empty_text(item.external_attachment_id)
        ]
    if not matchable:
        return None

    exact_paths = [
        item
        for item in matchable
        if (
            artifact_path
            and _non_empty_text(item.artifact_path) == artifact_path
        )
        or (
            source_saved_path
            and _non_empty_text(item.source_saved_path) == source_saved_path
        )
    ]
    if exact_paths:
        return min(
            exact_paths,
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    sha_candidates = [
        item for item in matchable if sha256 and _non_empty_text(item.sha256) == sha256
    ]
    identified_sha_candidates = {
        _non_empty_text(item.external_attachment_id)
        for item in sha_candidates
        if _non_empty_text(item.external_attachment_id)
    }
    if len(identified_sha_candidates) <= 1 and sha_candidates:
        return min(
            sha_candidates,
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    if attachment_name:
        exact_names = [
            item
            for item in matchable
            if _non_empty_text(item.attachment_name) == attachment_name
        ]
        if len(exact_names) == 1:
            return exact_names[0]
    return None


def _raw_attachment_match_target(
    attachment: MailAttachmentRecord,
    attachments: list[MailAttachmentRecord],
) -> MailAttachmentRecord | None:
    """Return a unique safe canonical row for one blank-identity duplicate."""

    if _non_empty_text(attachment.external_attachment_id) or _non_empty_text(
        attachment.attachment_name
    ):
        return None

    artifact_path = _non_empty_text(attachment.artifact_path)
    source_saved_path = _non_empty_text(attachment.source_saved_path)
    sha256 = _non_empty_text(attachment.sha256)
    exact_paths = [
        item
        for item in attachments
        if item.id != attachment.id
        and (
            (artifact_path and _non_empty_text(item.artifact_path) == artifact_path)
            or (
                source_saved_path
                and _non_empty_text(item.source_saved_path) == source_saved_path
            )
        )
    ]
    if exact_paths:
        fingerprints = {_non_empty_text(item.sha256) for item in [attachment, *exact_paths]} - {""}
        if len(fingerprints) > 1:
            return None
        return min(
            [attachment, *exact_paths],
            key=lambda item: (
                not bool(_non_empty_text(item.external_attachment_id)),
                not bool(_non_empty_text(item.attachment_name)),
                item.id,
            ),
        )

    if not sha256:
        return None
    sha_candidates = [
        item
        for item in attachments
        if item.id != attachment.id and _non_empty_text(item.sha256) == sha256
    ]
    identified_ids = {
        _non_empty_text(item.external_attachment_id)
        for item in sha_candidates
        if _non_empty_text(item.external_attachment_id)
    }
    if len(identified_ids) != 1:
        return None
    return min(
        sha_candidates,
        key=lambda item: (
            not bool(_non_empty_text(item.attachment_name)),
            item.id,
        ),
    )


def _merge_raw_attachment_metadata(
    canonical: MailAttachmentRecord,
    duplicate: MailAttachmentRecord,
) -> None:
    for field in (
        "external_attachment_id",
        "attachment_name",
        "content_type",
        "attachment_size",
        "source_saved_path",
        "artifact_path",
        "sha256",
        "preview_status",
        "file_name",
    ):
        if not getattr(canonical, field) and getattr(duplicate, field):
            setattr(canonical, field, getattr(duplicate, field))
    canonical.merged_ids = tuple(sorted({*canonical.merged_ids, duplicate.id, *duplicate.merged_ids}))
    preferred_statuses = {"downloaded", "exists_same_hash", "raw_synced"}
    if (
        duplicate.download_status in preferred_statuses
        and canonical.download_status not in preferred_statuses
    ):
        canonical.download_status = duplicate.download_status


async def reconcile_raw_mail_attachment_duplicates(
    db: AsyncSession,
) -> dict[str, int]:
    """Merge only provably identical blank-identity rows through the mail owner.

    附件清单记在邮件往来记录的读单结果里：在每封邮件的清单里合并、删掉重复的；老库里还指着重复附件号的
    审核记录、证据原件照旧改指到留下的那个（先提交老库，再写回邮件）。"""

    messages = [
        mail for mail in await mail_store.list_mails(with_body=False)
        if mail.source == "outlook" and mail.customer_key == _profile().customer_key
    ]
    duplicate_to_canonical: dict[int, int] = {}
    attachment_by_id: dict[int, MailAttachmentRecord] = {}
    mail_by_attachment: dict[int, MailRecord] = {}
    unresolved = 0
    for message in messages:
        attachments = list(message.attachments)
        attachment_by_id.update({item.id: item for item in attachments})
        mail_by_attachment.update({item.id: message for item in attachments})
        for attachment in attachments:
            if _non_empty_text(attachment.external_attachment_id) or _non_empty_text(
                attachment.attachment_name
            ):
                continue
            target = _raw_attachment_match_target(attachment, attachments)
            if target is None or target.id == attachment.id:
                unresolved += 1
                continue
            duplicate_to_canonical[attachment.id] = target.id

    def resolve_target(attachment_id: int) -> int:
        seen: set[int] = set()
        target_id = duplicate_to_canonical[attachment_id]
        while target_id in duplicate_to_canonical and target_id not in seen:
            seen.add(target_id)
            target_id = duplicate_to_canonical[target_id]
        return target_id

    duplicate_to_canonical = {
        duplicate_id: resolve_target(duplicate_id)
        for duplicate_id in duplicate_to_canonical
    }
    duplicate_ids = set(duplicate_to_canonical)
    duplicate_to_canonical = {
        duplicate_id: canonical_id
        for duplicate_id, canonical_id in duplicate_to_canonical.items()
        if canonical_id not in duplicate_ids and canonical_id != duplicate_id
    }
    if not duplicate_to_canonical:
        return {
            "removed_duplicates": 0,
            "reassigned_references": 0,
            "unresolved_blank_identity_rows": unresolved,
        }

    for duplicate_id, canonical_id in duplicate_to_canonical.items():
        _merge_raw_attachment_metadata(
            attachment_by_id[canonical_id],
            attachment_by_id[duplicate_id],
        )

    reassigned_references = 0
    # 邮件待审记在 ERPNext 待办上（待审存取口）：指到重复附件的改指到留下的那个，当场写回。
    for review in await review_todo_store.list_reviews("mail", attachment_ids=sorted(duplicate_to_canonical)):
        review.mail_attachment_id = duplicate_to_canonical[review.mail_attachment_id]
        await review_todo_store.save_review(review)
        reassigned_references += 1
    touched: dict[int, MailRecord] = {}
    for duplicate_id in duplicate_to_canonical:
        touched[mail_by_attachment[duplicate_id].id] = mail_by_attachment[duplicate_id]
    for message in touched.values():
        await mail_store.update_mail(
            message.id, expected_modified=message.modified,
            attachments=[item for item in message.attachments if item.id not in duplicate_to_canonical],
        )
    return {
        "removed_duplicates": len(duplicate_to_canonical),
        "reassigned_references": reassigned_references,
        "unresolved_blank_identity_rows": unresolved,
    }


# 收件导入会改到的邮件栏（老邮件只写回真改了的栏）。
_IMPORT_FIELDS = (
    "customer_key", "workflow_key", "received_at", "conversation_id", "folder", "from_email", "from_name",
    "subject", "body_text", "body_html", "body_sha1", "sync_batch_id", "sync_source", "status", "agent_status",
    "agent_classification", "agent_summary", "agent_suggestion_json", "review_status", "review_reason",
    "action_hint",
)


async def import_raw_mail_bundle_from_report(
    db: AsyncSession,
    *,
    report_dir: str | Path | None = None,
) -> dict[str, Any]:
    profile = _profile()
    profile.require_enabled()
    """Import Mac-synced raw mail bundle rows into durable mail tables."""

    root = _report_dir(report_dir)
    raw_rows = _read_csv(root / profile.raw_messages_csv)
    attachment_rows = _load_raw_attachment_rows(root)
    sync_batch_id = _raw_sync_batch_id(root, raw_rows)
    imported_messages = 0
    updated_messages = 0
    imported_attachments = 0
    silent_outgoing_non_invoice_ids: set[int] = set()
    silent_outgoing_invoice_ids: set[int] = set()

    # 收过的邮件一次取回（同来源、同外部邮件号认作同一封，取号最小的那封）。
    known: dict[str, MailRecord] = {}
    wanted_ids = [_stable_external_message_id(row) for row in raw_rows]
    for mail in await mail_store.list_mails(external_message_ids=wanted_ids) if wanted_ids else []:
        if mail.source == "outlook" and (
            mail.external_message_id not in known or mail.id < known[mail.external_message_id].id
        ):
            known[mail.external_message_id] = mail

    for row in raw_rows:
        external_message_id = _stable_external_message_id(row)
        existing = known.get(external_message_id)
        message_attachment_rows = attachment_rows.get(external_message_id, [])
        if existing is None:
            message = MailRecord(
                id=0,
                source="outlook",
                customer_key=profile.customer_key,
                workflow_key=profile.workflow_key,
                external_message_id=external_message_id,
                conversation_id=row.get("conversation_id") or None,
                folder=row.get("folder") or None,
                received_at=_parse_dt(row.get("received")),
                from_email=row.get("from_email") or None,
                from_name=row.get("from_name") or None,
                subject=row.get("subject") or None,
                body_text=row.get("body_text") or None,
                body_html=row.get("body_html") or None,
                body_sha1=row.get("body_sha1") or None,
                sync_batch_id=sync_batch_id,
                sync_source=profile.sync_source,
                status="pending",
                agent_status="not_run",
                review_status="needs_review",
                review_reason=row.get("raw_filter_reason") or profile.raw_candidate_review_reason,
                action_hint=profile.agent_action_hint,
                created_at=utc_now(),
            )
            before: dict[str, Any] | None = None
        else:
            message = existing
            before = {name: getattr(message, name) for name in _IMPORT_FIELDS}
            message.customer_key = profile.customer_key
            message.workflow_key = profile.workflow_key
            message.received_at = message.received_at or _parse_dt(row.get("received"))
            message.conversation_id = row.get("conversation_id") or message.conversation_id
            message.folder = row.get("folder") or message.folder
            message.from_email = row.get("from_email") or message.from_email
            message.from_name = row.get("from_name") or message.from_name
            message.subject = row.get("subject") or message.subject
            message.body_text = row.get("body_text") or message.body_text
            message.body_html = row.get("body_html") or message.body_html
            message.body_sha1 = row.get("body_sha1") or message.body_sha1
            message.sync_batch_id = sync_batch_id
            message.sync_source = profile.sync_source
            message.agent_status = message.agent_status or "not_run"
            if message.review_status not in TERMINAL_REVIEW_STATUSES:
                message.status = message.status if message.status not in {"done"} else "pending"
                message.review_status = message.review_status or "needs_review"
                message.review_reason = row.get("raw_filter_reason") or message.review_reason
                message.action_hint = message.action_hint or profile.agent_action_hint
            updated_messages += 1

        admission = apply_outgoing_mail_admission(
            message,
            attachment_names=tuple(
                str(item.get("attachment_name") or "")
                for item in message_attachment_rows
            ),
            evidence_types=tuple(
                "raw_mail_attachment" for _ in message_attachment_rows
            ),
            content_types=tuple(
                str(item.get("content_type") or "")
                for item in message_attachment_rows
            ),
        )
        if existing is None:
            # 收到就建往来记录（邮件号由邮件口接着往下排），附件随后挂上再写回清单。
            message = await mail_store.insert_mail(message)
            known[external_message_id] = message
            imported_messages += 1
        attachments_before = [dict(vars(item)) for item in message.attachments]

        for attachment_row in message_attachment_rows:
            attachment_name = str(attachment_row.get("attachment_name") or "").strip()
            external_attachment_id = str(
                attachment_row.get("attachment_id") or ""
            ).strip()
            sha256 = str(attachment_row.get("sha256") or "").strip()
            artifact_path = _report_artifact_path(
                root,
                attachment_row.get("artifact_path"),
            )
            source_saved_path = str(
                attachment_row.get("saved_path") or ""
            ).strip()
            existing_attachment = _find_existing_raw_mail_attachment(
                message.attachments,
                external_attachment_id=external_attachment_id,
                attachment_name=attachment_name,
                sha256=sha256,
                artifact_path=artifact_path,
                source_saved_path=source_saved_path,
            )
            if existing_attachment is None:
                now = utc_now()
                existing_attachment = MailAttachmentRecord(
                    id=mail_store.next_attachment_id(message), mail_message_id=message.id,
                    created_at=now, updated_at=now,
                )
                message.attachments.append(existing_attachment)
                imported_attachments += 1
            if external_attachment_id:
                existing_attachment.external_attachment_id = external_attachment_id
            if attachment_name:
                existing_attachment.attachment_name = attachment_name
            if attachment_row.get("content_type"):
                existing_attachment.content_type = attachment_row.get("content_type")
            if attachment_row.get("attachment_size") not in (None, ""):
                existing_attachment.attachment_size = _parse_int(
                    attachment_row.get("attachment_size")
                )
            existing_attachment.evidence_type = "raw_mail_attachment"
            incoming_download_status = str(
                attachment_row.get("download_status") or ""
            ).strip()
            good_download_statuses = {"downloaded", "exists_same_hash", "raw_synced"}
            if incoming_download_status and not (
                incoming_download_status == "failed"
                and existing_attachment.download_status in good_download_statuses
            ):
                existing_attachment.download_status = incoming_download_status
            if source_saved_path:
                existing_attachment.source_saved_path = source_saved_path
            if artifact_path:
                existing_attachment.artifact_path = artifact_path
            if sha256:
                existing_attachment.sha256 = sha256
            existing_attachment.preview_status = "raw_synced" if existing_attachment.artifact_path else existing_attachment.preview_status

        # 原件字节原样挂成这条往来记录的私有附件（同指纹挂过的邮件口跳过）；挂好的记下文件号，随清单一起写回。
        for attachment in message.attachments:
            if attachment.file_name:
                continue
            path = resolve_mail_attachment_path(attachment)
            if path is not None:
                attachment.file_name = await mail_store.attach_original(message, attachment, path.read_bytes())

        changes: dict[str, Any] = {}
        if [dict(vars(item)) for item in message.attachments] != attachments_before:
            changes["attachments"] = message.attachments
        if before is not None:
            changes.update({
                name: getattr(message, name) for name in _IMPORT_FIELDS if getattr(message, name) != before[name]
            })
        # 只有收件批次号变了（每次收件都会变）不写：往来记录每改一次 ERPNext 都记一条修改记录。
        if changes and set(changes) != {"sync_batch_id"}:
            message = await mail_store.update_mail(message.id, expected_modified=message.modified if "attachments" in changes else None, **changes)
            known[external_message_id] = message

        if admission == "outgoing_non_invoice":
            silent_outgoing_non_invoice_ids.add(int(message.id))
        elif admission == "outgoing_invoice":
            silent_outgoing_invoice_ids.add(int(message.id))

    attachment_reconciliation = (
        await reconcile_raw_mail_attachment_duplicates(db)
    )
    await db.commit()
    return {
        "report_dir": str(root),
        "raw_message_rows": len(raw_rows),
        "raw_attachment_rows": sum(len(items) for items in attachment_rows.values()),
        "imported_messages": imported_messages,
        "updated_messages": updated_messages,
        "imported_attachments": imported_attachments,
        "silent_outgoing_non_invoice": len(silent_outgoing_non_invoice_ids),
        "silent_outgoing_invoice": len(silent_outgoing_invoice_ids),
        "attachment_reconciliation": attachment_reconciliation,
    }


async def import_mail_workbench_from_report(
    db: AsyncSession,
    *,
    report_dir: str | Path | None = None,
) -> dict[str, Any]:
    """Import the raw mail bundle synced into the report directory."""

    _profile().require_enabled()

    raw = await import_raw_mail_bundle_from_report(db, report_dir=report_dir)
    return {
        "report_dir": raw.get("report_dir"),
        "raw": raw,
        "report_consumed_messages": 0,
        "business_followup_notices": 0,
        "explanation_backfills": 0,
        "agent_runtime": "business_agent_semantic_runtime.v1",
        "raw_message_rows": raw.get("raw_message_rows", 0),
        "raw_attachment_rows": raw.get("raw_attachment_rows", 0),
        "imported_messages": int(raw.get("imported_messages", 0)),
        "updated_messages": int(raw.get("updated_messages", 0)),
        "imported_attachments": int(raw.get("imported_attachments", 0)),
    }


def is_outgoing_self(mail: Any) -> bool:
    """我方自己发出的邮件（发件地址是我方、或在“已发送”文件夹，且不是对方地址）。"""

    email = str(mail.from_email or "").lower()
    folder = str(mail.folder or "").lower()
    params = _profile().direction
    return all(str(token).lower() not in email for token in params.counterparty_email_tokens) and (
        any(str(token).lower() in email for token in params.own_email_tokens)
        or any(str(token).lower() in folder for token in params.sent_folder_tokens)
    )


def _technical_failure(mail: Any) -> bool:
    return str(mail.agent_status or "") in TECHNICAL_FAILURE_PROCESSING_STATUSES


def _status_matches(mail: MailRecord, status: str, reply_required_ids: set[int]) -> bool:
    status = str(status or "pending")
    technical_failure = _technical_failure(mail)
    if status == "pending":
        return not is_outgoing_self(mail) and (
            technical_failure
            or mail.review_status in OPEN_REVIEW_STATUSES
            or mail.id in reply_required_ids
        )
    if status == "done":
        return (
            not technical_failure
            and mail.review_status in TERMINAL_REVIEW_STATUSES
            and mail.id not in reply_required_ids
        )
    if status == "failed":
        return technical_failure or mail.review_status == "failed"
    if status == "all":
        return True
    return not technical_failure and not is_outgoing_self(mail) and mail.review_status == status


def _newest_first(mails: list[MailRecord]) -> list[MailRecord]:
    """收到时刻倒序（没有收到时刻的排最后）、号倒序。"""

    return sorted(
        mails,
        key=lambda mail: (mail.received_at is not None, mail.received_at or datetime.min, mail.id),
        reverse=True,
    )


async def _customer_mails(customer_key: str, *, with_body: bool = False) -> list[MailRecord]:
    return [mail for mail in await mail_store.list_mails(with_body=with_body) if mail.customer_key == customer_key]


async def _reply_required_ids(db: Any, mails: list[MailRecord], *, thread_mails: list[MailRecord]) -> set[int]:
    if db is None:
        raise ValueError("mail_reply_required_needs_db")
    return await mail_reply_required_ids(db, _profile().reply_tracking, mails, thread_mails=thread_mails)


async def _status_mails(
    db: Any, status: str, *, customer_key: str, with_body: bool = False,
) -> tuple[list[MailRecord], set[int], list[MailRecord]]:
    """（符合该工作台状态的邮件按新到旧, 本客户待回复的邮件号, 本客户全部邮件）。"""

    mails = await _customer_mails(customer_key, with_body=with_body)
    reply_ids = (
        await _reply_required_ids(db, mails, thread_mails=mails)
        if str(status or "pending") in {"pending", "done"} else set()
    )
    return _newest_first([mail for mail in mails if _status_matches(mail, status, reply_ids)]), reply_ids, mails


async def workbench_status_mails(
    status: str = "pending",
    *,
    customer_key: str | None = None,
    with_body: bool = False,
    db=None,
) -> list[MailRecord]:
    """本客户符合该工作台状态（含待回复）的邮件，收到时刻倒序、号倒序。待处理、已办结两种要带 ``db``（待回复要查老库）。"""

    found, _reply_ids, _all = await _status_mails(
        db, status, customer_key=customer_key or _profile().customer_key, with_body=with_body,
    )
    return found


async def _with_bodies(mails: list[MailRecord]) -> list[MailRecord]:
    """列表先不取正文；要展示的那几封再取一次全文（顺序不变）。"""

    full = await mail_store.get_mails(mail.id for mail in mails)
    return [full.get(mail.id, mail) for mail in mails]


async def _load_review_decisions(db: AsyncSession, mails: list[MailRecord]) -> None:
    """邮件待审记在 ERPNext 待办上（待审存取口）：按邮件号查出来放到邮件上（原来随邮件一起取），按审核号先后。"""

    ids = sorted({int(mail.id) for mail in mails})
    found: dict[int, list[review_todo_store.MailReview]] = {mail_id: [] for mail_id in ids}
    if ids:
        rows = await review_todo_store.list_reviews("mail", source_ids=ids)
        for row in rows:
            found.setdefault(int(row.mail_message_id), []).append(row)
    for mail in mails:
        mail.review_decisions = found.get(int(mail.id), [])


async def _display_mail_files(mails: list[MailRecord]) -> dict[int, dict[str, Any]]:
    if not any(mail.attachments for mail in mails):
        return {}
    erp = mail_store._ledger()
    try:
        return await find_mail_attachment_files(erp, mails)
    finally:
        await erp.close()


def _serialize_attachment(item: MailAttachmentRecord, file: dict[str, Any] | None) -> dict[str, Any]:
    filename = item.attachment_name or (file["file_name"] if file else None)
    is_workbook = bool(file and Path(filename or "").suffix.lower() in {".xlsx", ".xlsm"})
    return {
        "id": item.id,
        "mail_message_id": item.mail_message_id,
        "attachment_name": filename,
        "content_type": item.content_type,
        "attachment_size": item.attachment_size,
        "evidence_type": item.evidence_type,
        "download_status": item.download_status,
        "source_saved_path": None,
        "artifact_path": None,
        "sha256": item.sha256,
        "preview_status": item.preview_status,
        "has_artifact": file is not None,
        "workbook_preview_url": f"/api/mail-workbench/attachments/{item.id}/workbook-preview" if is_workbook else None,
    }


def _serialize_decision(item: review_todo_store.MailReview) -> dict[str, Any]:
    payload = _json_or_empty(item.final_data_json)
    return {
        **({"case_explanation": payload["case_explanation"]} if "case_explanation" in payload else {}),
        "id": item.id,
        "mail_message_id": item.mail_message_id,
        "mail_attachment_id": item.mail_attachment_id,
        "decision_status": item.decision_status,
        "decision_type": item.decision_type,
        "reviewer": item.reviewer,
        "source": item.source,
        "final_data_json": item.final_data_json,
        "notes": item.notes,
        "created_at": item.created_at,
        "reviewed_at": item.reviewed_at,
    }


def _thread_context_message(item: MailRecord) -> dict[str, Any]:
    direction, direction_label = _mail_direction(item)
    return {
        "id": item.id,
        "received_at": item.received_at,
        "from_email": item.from_email,
        "from_name": item.from_name,
        "display_sender": _mail_sender_display(item),
        "mail_direction": direction,
        "mail_direction_label": direction_label,
        "subject": item.subject,
        "agent_classification": _canonical_agent_classification(item.agent_classification),
        "review_status": item.review_status,
        "attachment_count": len(item.attachments or []),
    }


def _should_collapse_mail_threads(status: str) -> bool:
    return str(status or "pending") in OPEN_REVIEW_STATUSES


def _normalize_subject_for_report_match(value: Any) -> str:
    text = str(value or "").strip().lower()
    text = re.sub(r"^(回复|答复|转发|fw|fwd|re)\s*[:：]\s*", "", text, flags=re.I)
    text = re.sub(r"\s+", " ", text)
    return text


def _thread_group_key(item: MailRecord) -> str:
    conversation_id = str(item.conversation_id or "").strip()
    if not conversation_id:
        return f"message:{item.id}"
    classification = _canonical_agent_classification(item.agent_classification) or "unclassified"
    if classification in _profile().thread_split_classifications:
        received_day = item.received_at.date().isoformat() if item.received_at else "no-date"
        subject = _normalize_subject_for_report_match(item.subject) or "no-subject"
        return f"conversation:{conversation_id}:{classification}:{received_day}:{subject}"
    return f"conversation:{conversation_id}:{classification}"


def _apply_thread_group_metadata(payload: dict[str, Any], rows: list[MailRecord]) -> dict[str, Any]:
    ordered = sorted(rows, key=lambda row: (row.received_at or datetime.min, row.id), reverse=True)
    classifications = sorted(
        {
            _canonical_agent_classification(row.agent_classification)
            for row in ordered
            if _canonical_agent_classification(row.agent_classification)
        }
    )
    payload.update(
        {
            "thread_group_key": _thread_group_key(ordered[0]) if ordered else None,
            "thread_group_count": len(ordered),
            "thread_group_open_count": sum(1 for row in ordered if row.review_status in OPEN_REVIEW_STATUSES),
            "thread_group_attachment_count": sum(len(row.attachments or []) for row in ordered),
            "thread_group_latest_at": ordered[0].received_at if ordered else None,
            "thread_group_classifications": classifications,
        }
    )
    return payload


def _json_or_empty(value: str | None) -> dict[str, Any]:
    if not value:
        return {}
    try:
        loaded = json.loads(value)
    except (TypeError, json.JSONDecodeError):
        return {}
    return loaded if isinstance(loaded, dict) else {}


MAIL_STRUCTURED_CLASSIFICATIONS = {"po_order", "invoice", "customer_statement", "quality_reject"}
MAIL_DECISION_METADATA_KEYS = {
    "applied_by",
    "note",
    "notes",
    "reviewer",
    "review_status",
    "decision_type",
    "source_mail_message_id",
    "schema_version",
}


def _mail_payload_has_business_fields(payload: dict[str, Any]) -> bool:
    if not payload:
        return False
    business_keys = {
        "po_order",
        "po_numbers",
        "shipment_nums",
        "weights_g_text",
        "dates",
        "invoice_numbers",
        "reject_or_deduction_clues",
        "customer_statement_summary",
        "quality_reject_business_summary",
        "po_order_plan_match",
        "invoice_report_match",
        "quality_reject_report_match",
    }
    if business_keys.intersection(payload):
        return True
    return any(key not in MAIL_DECISION_METADATA_KEYS and value not in (None, "", [], {}) for key, value in payload.items())


def _mail_decision_business_priority(status: Any) -> int:
    value = str(status or "")
    if value in {"approved", "applied"}:
        return 2
    if value == "skipped":
        return 1
    return 0


def _latest_mail_final_payload(message: MailRecord) -> tuple[dict[str, Any], str | None]:
    decisions = sorted(
        message.review_decisions or [],
        key=lambda item: (
            _mail_decision_business_priority(item.decision_status),
            item.reviewed_at or item.created_at or datetime.min,
            item.id,
        ),
        reverse=True,
    )
    for decision in decisions:
        payload = _json_or_empty(decision.final_data_json)
        if _mail_payload_has_business_fields(payload):
            return payload, decision.decision_type
    links = sorted(mail_links_for(message), key=lambda item: (item.updated_at or item.created_at or datetime.min, item.id), reverse=True)
    for link in links:
        payload = _json_or_empty(link.payload_json)
        manual_review = payload.get("manual_review") if isinstance(payload.get("manual_review"), dict) else {}
        final_data = manual_review.get("final_data") if isinstance(manual_review.get("final_data"), dict) else {}
        if _mail_payload_has_business_fields(final_data):
            return final_data, str(manual_review.get("decision_type") or "") or None
    return {}, None


def _canonical_mail_edit_payload(message: MailRecord) -> dict[str, Any]:
    final_payload, decision_type = _latest_mail_final_payload(message)
    payload = dict(final_payload) if final_payload else _json_display_dict(message.agent_suggestion_json)
    classification = _canonical_agent_classification(
        str(payload.get("classification") or decision_type or message.agent_classification or "")
    )
    if classification:
        payload["classification"] = classification
    return payload


def _mail_workbench_capabilities(
    message: MailRecord,
    *,
    canonical_payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload = canonical_payload if isinstance(canonical_payload, dict) else _json_display_dict(message.agent_suggestion_json)
    classification = _canonical_agent_classification(
        str(payload.get("classification") or message.agent_classification or "")
    )
    has_business_candidate = classification in MAIL_STRUCTURED_CLASSIFICATIONS or bool(mail_links_for(message))
    can_retract = has_business_candidate and message.review_status in {"approved", "applied"}
    return {
        "schema_version": "mail_workbench_capabilities.v1",
        "data_owner": "mail_workbench_service",
        "structured_data_owner": "mail_review_decision.final_data_json",
        "can_edit": has_business_candidate,
        "can_retract": can_retract,
        "retract_mode": "append_rejected_decision_and_disable_business_links" if can_retract else None,
        "business_fact_delete_enabled": False,
        "presentation_contract": "shared_semantics_surface_specific_layout",
    }


def _serialize_message(
    item: MailRecord,
    *,
    attachment_files: dict[int, dict[str, Any]],
    include_detail: bool = False,
    thread_rows: list[MailRecord] | None = None,
    communication_reply_required: bool = False,
    persisted_presentation: MessagePresentation | None = None,
    technical_failure: dict[str, Any] | None = None,
) -> dict[str, Any]:
    direction, direction_label = _mail_direction(item)
    if include_detail:
        display_presentation = _profile().build_presentation(
            item,
            persisted=persisted_presentation,
        )
    else:
        display_presentation = persisted_presentation_payload(
            persisted_presentation,
            message=item,
        ) or _profile().build_presentation(item)
    payload = {
        "id": item.id,
        "source": item.source,
        "customer_key": item.customer_key,
        "workflow_key": item.workflow_key,
        "external_message_id": item.external_message_id,
        "conversation_id": item.conversation_id,
        "folder": item.folder,
        "received_at": item.received_at,
        "from_email": item.from_email,
        "from_name": item.from_name,
        "subject": item.subject,
        "body_sha1": item.body_sha1,
        "sync_batch_id": item.sync_batch_id,
        "sync_source": item.sync_source,
        "status": item.status,
        "agent_status": item.agent_status,
        "agent_classification": item.agent_classification,
        "agent_confidence": item.agent_confidence,
        "agent_summary": item.agent_summary,
        "agent_suggestion_json": item.agent_suggestion_json,
        "review_status": item.review_status,
        "review_reason": item.review_reason,
        "action_hint": item.action_hint,
        "mail_direction": direction,
        "mail_direction_label": direction_label,
        "display_sender": _mail_sender_display(item),
        "presentation_summary": presentation_summary(
            display_presentation,
            default_headline="邮件内容待核对",
            default_ai_advice="请查看原文和附件。",
            default_source_summary="邮件正文待核对。",
        ),
        "workbench_capabilities": _mail_workbench_capabilities(item),
        "created_at": item.created_at,
        "updated_at": item.updated_at,
        "attachment_count": len(item.attachments or []),
        "business_link_count": len(mail_links_for(item)),
        "attachments": [
            _serialize_attachment(attachment, attachment_files.get(attachment.id)) for attachment in item.attachments
        ],
    }
    payload["display_summary"] = payload["presentation_summary"]["headline"]
    if technical_failure:
        category = normalize_mail_display_text(
            str(technical_failure.get("category") or "")
        )[:80]
        reason = normalize_mail_display_text(
            str(technical_failure.get("reason") or "")
        )[:500]
        summary = (
            f"{category or 'runtime_failure'}：{reason or 'Agent 技术故障'}。"
            "该邮件已隔离，未作为正常完成或业务 Review。"
        )
        payload["technical_failure"] = technical_failure
        payload["display_summary"] = summary
    if communication_reply_required:
        payload.update(
            {
                "communication_status_override": "reply_required",
                "communication_requested_action_zh": "客户来件已完成数据处理，但同会话尚未看到我方后续回复。",
                "communication_reply_reason": "数据处理闭环不等于客户沟通闭环；需要回复或确认无需回复后关闭。",
            }
        )
    payload = _apply_thread_group_metadata(payload, thread_rows or [item])
    payload["canonical_projection"] = build_mail_status_projection(
        payload,
        consumer=_profile().status_projection_consumer,
    )
    if include_detail:
        reply_context = _mail_reply_context(item)
        payload["body_text"] = item.body_text
        payload["body_html"] = item.body_html
        payload["display_body_text"] = mail_display_body_text(item)
        payload["display_current_reply_text"] = reply_context["current_reply_text"]
        payload["display_thread_context_text"] = reply_context["thread_context_text"]
        payload["thread_context_messages"] = [
            _thread_context_message(row)
            for row in sorted(
                thread_rows or [item],
                key=lambda row: (row.received_at or datetime.min, row.id),
                reverse=True,
            )[:80]
        ]
        payload["review_decisions"] = [_serialize_decision(decision) for decision in item.review_decisions or []]
        canonical_payload = _canonical_mail_edit_payload(item)
        payload["canonical_data_json"] = json.dumps(canonical_payload, ensure_ascii=False) if canonical_payload else None
        payload["workbench_capabilities"] = _mail_workbench_capabilities(
            item,
            canonical_payload=canonical_payload,
        )
        payload["business_links"] = [
            {
                "id": link.id,
                "mail_message_id": link.mail_message_id,
                "mail_attachment_id": link.mail_attachment_id,
                "business_type": link.business_type,
                "business_key": link.business_key,
                "payload_json": link.payload_json,
                "status": link.status,
                "created_at": link.created_at,
                "updated_at": link.updated_at,
            }
            for link in mail_links_for(item)
        ]
        payload["presentation"] = display_presentation
    return payload


async def list_mail_workbench_messages(
    db: AsyncSession,
    *,
    customer_key: str | None = None,
    status: str = "pending",
    page: int = 1,
    page_size: int = 40,
) -> dict[str, Any]:
    customer_key = customer_key or _profile().customer_key
    # 只读：报表由邮件同步流水线上传后走正式导入入口落库，列表读取不再导入。
    rows, reply_ids, _all = await _status_mails(db, status, customer_key=customer_key)
    if _should_collapse_mail_threads(status):
        technical_failures = await latest_source_technical_failures(
            db,
            source_refs=(f"mail:{row.id}" for row in rows),
        )
        grouped: dict[str, list[MailRecord]] = {}
        for row in rows:
            grouped.setdefault(_thread_group_key(row), []).append(row)
        groups = sorted(
            grouped.values(),
            key=lambda items: max((row.received_at or datetime.min, row.id) for row in items),
            reverse=True,
        )
        total = len(groups)
        start = max(page - 1, 0) * page_size
        page_groups = groups[start : start + page_size]
        page_entries = [
            (
                group,
                next(
                    (
                        row
                        for row in group
                        if technical_failures.get(f"mail:{row.id}")
                    ),
                    group[0],
                ),
            )
            for group in page_groups
        ]
        representatives = await _with_bodies([row for _group, row in page_entries])
        page_entries = [(group, row) for (group, _light), row in zip(page_entries, representatives)]
        presentation_by_id = await load_business_message_presentations(
            db,
            source_channel="mail",
            source_ids=(representative.id for _group, representative in page_entries),
        )
        items: list[dict[str, Any]] = []
        # Replies are outside the pending rows used to build each display
        # group. Use the existing full-thread closure predicate for badges.
        reply_required_ids = {row.id for _group, row in page_entries if row.id in reply_ids}
        await load_mail_link_views(db, [row for _group, row in page_entries])
        attachment_files = await _display_mail_files(representatives)
        for group, representative in page_entries:
            technical_failure = technical_failures.get(
                f"mail:{representative.id}"
            )
            items.append(
                _serialize_message(
                    representative,
                    attachment_files=attachment_files,
                    thread_rows=group,
                    communication_reply_required=(
                        not technical_failure
                        and str(status or "pending") == "pending"
                        and representative.id in reply_required_ids
                    ),
                    persisted_presentation=presentation_by_id.get(int(representative.id)),
                    technical_failure=technical_failure,
                )
            )
        return {
            "items": items,
            "total": int(total),
            "page": page,
            "page_size": page_size,
        }
    total = len(rows)
    offset = max(page - 1, 0) * page_size
    rows = await _with_bodies(rows[offset : offset + page_size])
    presentation_by_id = await load_business_message_presentations(
        db,
        source_channel="mail",
        source_ids=(row.id for row in rows),
    )
    technical_failures = await latest_source_technical_failures(
        db,
        source_refs=(f"mail:{row.id}" for row in rows),
    )
    reply_required_ids = {row.id for row in rows if row.id in reply_ids}
    await load_mail_link_views(db, rows)
    attachment_files = await _display_mail_files(rows)
    return {
        "items": [
            _serialize_message(
                row,
                attachment_files=attachment_files,
                communication_reply_required=str(status or "pending") == "pending" and row.id in reply_required_ids,
                persisted_presentation=presentation_by_id.get(int(row.id)),
                technical_failure=technical_failures.get(f"mail:{row.id}"),
            )
            for row in rows
        ],
        "total": int(total),
        "page": page,
        "page_size": page_size,
    }


async def count_mail_workbench_conversations(
    db: AsyncSession,
    *,
    customer_key: str | None = None,
    status: str = "pending",
) -> int:
    """Conversation count for one workbench status without loading full rows.

    Reuses the same status predicate and thread group key as
    ``list_mail_workbench_messages``: open statuses collapse threads, so their
    total is the conversation count rather than the raw row count; other
    statuses are a plain row count.
    """

    customer_key = customer_key or _profile().customer_key
    status = str(status or "pending")
    rows, _reply_ids, _all = await _status_mails(db, status, customer_key=customer_key)
    if not _should_collapse_mail_threads(status):
        return len(rows)
    return len({_thread_group_key(row) for row in rows})


def _pending_summary_projection_payload(
    row: Any,
    *,
    technical_failure: dict[str, Any] | None,
    communication_reply_required: bool,
) -> dict[str, Any]:
    """Minimal payload covering the fields build_mail_status_projection reads."""

    payload: dict[str, Any] = {
        "id": row.id,
        "review_status": row.review_status,
        "agent_status": row.agent_status,
        "mail_direction": _mail_direction(row)[0],
        "agent_suggestion_json": row.agent_suggestion_json,
    }
    if technical_failure:
        payload["technical_failure"] = technical_failure
    if communication_reply_required:
        payload["communication_status_override"] = "reply_required"
    return payload


async def summarize_mail_workbench_pending(
    db: AsyncSession,
    *,
    customer_key: str | None = None,
    conversation_limit: int = 1000,
) -> dict[str, Any]:
    """One lightweight pending read for the message platform summary.

    Returns the pending conversation total plus the reply_required (with its
    message ids) and requires_user_action counts the summary previously derived from up to
    ``conversation_limit`` serialized workbench items. Attachments, business
    links, presentations and full serialization are skipped; the flags come
    from the same build_mail_status_projection the summary consumed.
    """

    customer_key = customer_key or _profile().customer_key
    rows, reply_ids, _all = await _status_mails(db, "pending", customer_key=customer_key)
    technical_failures = await latest_source_technical_failures(
        db,
        source_refs=(f"mail:{row.id}" for row in rows),
    )
    grouped: dict[str, list[Any]] = {}
    for row in rows:
        grouped.setdefault(_thread_group_key(row), []).append(row)
    groups = sorted(
        grouped.values(),
        key=lambda items: max((row.received_at or datetime.min, row.id) for row in items),
        reverse=True,
    )
    representatives = [
        next(
            (row for row in group if technical_failures.get(f"mail:{row.id}")),
            group[0],
        )
        for group in groups[: max(0, int(conversation_limit))]
    ]
    reply_required_ids = {row.id for row in representatives if row.id in reply_ids}
    reply_required: list[int] = []
    action = 0
    for row in representatives:
        technical_failure = technical_failures.get(f"mail:{row.id}")
        projection = build_mail_status_projection(
            _pending_summary_projection_payload(
                row,
                technical_failure=technical_failure,
                communication_reply_required=(
                    not technical_failure and row.id in reply_required_ids
                ),
            )
        )
        detail = projection.get("detail") if isinstance(projection.get("detail"), dict) else {}
        if detail.get("communication_status") == "reply_required":
            reply_required.append(int(row.id))
        if projection.get("requires_user_action"):
            action += 1
    return {
        "total": len(groups),
        "reply_required": len(reply_required),
        # 待回复的那几封：消息页计数、大屏提醒和“要你处理”的待回复卡读的都是这一份。
        "reply_required_ids": reply_required,
        "action": action,
    }


async def get_mail_workbench_message_detail(
    db: AsyncSession,
    *,
    message_id: int,
) -> dict[str, Any] | None:
    row = await mail_store.get_mail(int(message_id))
    if row is None:
        return None
    await _load_review_decisions(db, [row])
    presentation_by_id = await load_business_message_presentations(
        db,
        source_channel="mail",
        source_ids=[row.id],
    )
    customer_mails = await _customer_mails(row.customer_key)
    thread_rows = [row]
    if row.conversation_id:
        thread_group_key = _thread_group_key(row)
        thread_rows = [
            row if item.id == row.id else item
            for item in _newest_first(customer_mails)
            if item.conversation_id == row.conversation_id
            and _thread_group_key(item) == thread_group_key
        ]
    await load_mail_link_views(db, [row])
    attachment_files = await _display_mail_files([row])
    payload = _serialize_message(
        row,
        attachment_files=attachment_files,
        include_detail=True,
        thread_rows=thread_rows,
        communication_reply_required=row.id in await _reply_required_ids(db, [row], thread_mails=customer_mails),
        persisted_presentation=presentation_by_id.get(int(row.id)),
        technical_failure=(
            await latest_source_technical_failures(
                db,
                source_refs=(f"mail:{row.id}",),
            )
        ).get(f"mail:{row.id}"),
    )
    payload["business_agent_decisions"] = await decisions_for_source_object(
        db=db,
        source_kind="mail",
        source_id=row.id,
    )
    current_payload, current_record_type = latest_owner_payload(
        payload["business_agent_decisions"]
    )
    if current_payload and current_record_type:
        canonical_payload = {
            **current_payload,
            "classification": current_record_type,
        }
        payload["canonical_data_json"] = json.dumps(
            canonical_payload,
            ensure_ascii=False,
        )
        payload["workbench_capabilities"] = (
            _mail_workbench_capabilities(
                row,
                canonical_payload=canonical_payload,
            )
        )
    canonical_payload = _json_or_empty(payload.get("canonical_data_json"))
    display_presentation = _profile().build_presentation(
        row,
        canonical_payload=canonical_payload or None,
        persisted=presentation_by_id.get(int(row.id)),
    )
    payload["presentation"] = display_presentation
    payload["presentation_summary"] = presentation_summary(
        display_presentation,
        default_headline="邮件内容待核对",
        default_ai_advice="请查看原文和附件。",
        default_source_summary="邮件正文待核对。",
    )
    return payload


_PO_BOUNDARY_MATCH_PATTERN_CACHE: dict[str, re.Pattern[str]] = {}


def _po_boundary_pattern(token: str) -> re.Pattern[str]:
    """A PO token must sit on non-alphanumeric (or string) boundaries.

    ``210027122`` is an identity, not a substring: ``PO-2100271220`` must not
    match it. Tokens containing glob metacharacters are still rejected by the
    caller (the old SQL GLOB contract) instead of silently widening.
    """

    pattern = _PO_BOUNDARY_MATCH_PATTERN_CACHE.get(token)
    if pattern is None:
        pattern = re.compile(rf"(?:^|[^a-z0-9]){re.escape(token)}(?:$|[^a-z0-9])")
        _PO_BOUNDARY_MATCH_PATTERN_CACHE[token] = pattern
    return pattern


def _mail_month_bounds(month: str) -> tuple[datetime, datetime] | None:
    """(start, end) datetimes covering a ``YYYY-MM`` month, or None."""

    match = re.match(r"^(\d{4})-(\d{2})$", str(month or "").strip())
    if not match:
        return None
    year, month_no = int(match.group(1)), int(match.group(2))
    if not 1 <= month_no <= 12:
        return None
    start = datetime(year, month_no, 1)
    end = datetime(year + 1, 1, 1) if month_no == 12 else datetime(year, month_no + 1, 1)
    return start, end


async def search_mail_evidence(
    db: AsyncSession,
    *,
    keyword: str,
    keyword_match: str = "free_keyword",
    month: str | None = None,
    page: int = 1,
    page_size: int = 20,
) -> dict[str, Any]:
    """Bounded mail evidence search: subject / body / attachment names.

    Read-only (never triggers the workbench report import). A free keyword is
    matched case-insensitively as a literal over stored text fields; a
    ``po_number`` keyword is an identity and matches only on token boundaries
    (``210027122`` never hits ``2100271220``). Attachment names are matched on
    the mail's attachment list so one attachment hit keeps its message row. OCR contents of
    attachment files are NOT searched; the caller reports that coverage.
    Month, when given, filters ``received_at`` when the mails are read, before
    pagination, so a stable page never depends on which rows were fetched.
    """

    cleaned = str(keyword or "").strip()
    if not cleaned:
        raise ValueError("mail_evidence_search: keyword 不能为空")
    match_type = str(keyword_match or "free_keyword").strip()
    if match_type not in {"po_number", "free_keyword"}:
        raise ValueError("mail_evidence_search: keyword_match 只支持 po_number 或 free_keyword")
    safe_page = max(1, int(page or 1))
    safe_size = max(1, min(int(page_size or 20), 50))
    lowered_keyword = cleaned.lower()
    if match_type == "po_number":
        if any(char in lowered_keyword for char in "*?["):
            raise ValueError("mail_evidence_search: po_number 关键字包含通配符，拒绝执行")

        def keyword_hit(field_value: Any) -> bool:
            return bool(
                field_value
                and _po_boundary_pattern(lowered_keyword).search(str(field_value).lower())
            )
    else:

        def keyword_hit(field_value: Any) -> bool:
            return bool(field_value and lowered_keyword in str(field_value).lower())

    month_bounds = _mail_month_bounds(month) if month else None
    if month and month_bounds is None:
        raise ValueError("mail_evidence_search: month 必须是 YYYY-MM")
    since, until = month_bounds if month_bounds is not None else (None, None)
    # 标题、正文、附件名任一处命中（附件名在邮件的附件清单上）；月份在取数时就筛掉，再分页。
    matched = _newest_first([
        row for row in await mail_store.list_mails(since=since, until=until)
        if keyword_hit(row.subject)
        or keyword_hit(row.body_text)
        or any(keyword_hit(item.attachment_name) for item in row.attachments)
    ])
    total = len(matched)
    rows = matched[(safe_page - 1) * safe_size : safe_page * safe_size]

    items: list[dict[str, Any]] = []
    latest_received: list[Any] = []
    for row in rows:
        matched_fields: list[str] = []
        if keyword_hit(row.subject):
            matched_fields.append("subject")
        if keyword_hit(row.body_text):
            matched_fields.append("body_text")
        attachment_names = [
            str(item.attachment_name or "")
            for item in sorted(row.attachments or [], key=lambda a: int(a.id or 0))
        ]
        if any(keyword_hit(name) for name in attachment_names):
            matched_fields.append("attachment_name")
        latest_received.append(row.received_at)
        items.append(
            {
                "message_id": int(row.id),
                "subject": str(row.subject or "")[:300],
                "sender": str(row.from_name or row.from_email or "")[:200],
                "received_at": row.received_at,
                "customer_key": row.customer_key,
                "status": row.status,
                "attachment_count": len(attachment_names),
                "attachment_names": attachment_names[:10],
                "matched_fields": matched_fields,
                "body_excerpt": str(row.body_text or "")[:400],
                "detail_entrypoint": "mail_message_detail(message_id=<id>)",
            }
        )
    return {
        "items": items,
        "total": int(total),
        "page": safe_page,
        "page_size": safe_size,
        "searched_fields": ["subject", "body_text", "attachment_name"],
        "attachment_content_searched": False,
        "data_as_of": max((item for item in latest_received if item), default=None),
    }
