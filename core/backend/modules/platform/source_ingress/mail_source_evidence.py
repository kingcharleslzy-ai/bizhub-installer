"""Build reading evidence from the current email, its conversation and original attachments."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
from typing import Any
import unicodedata

from backend.modules.platform.agent_runtime.public import SourceManifestV1, build_source_manifest
from backend.modules.platform.evidence.public import read_mail_body, read_source_file
from backend.timeutils import utc_now

from . import mail_store
from .mail_store import MailAttachmentRecord, MailRecord


_HTML_MARKUP_RE = re.compile(
    r"<(?:html|body|table|tr|td|th|p|div|br)\b",
    re.IGNORECASE,
)


def _html_table_row_text(
    *,
    table_index: int,
    row_index: int,
    headers: list[str],
    cells: list[str],
) -> str:
    fields = [
        f"{(headers[index] if index < len(headers) and headers[index] else f'column_{index + 1}')}: {cell}"
        for index, cell in enumerate(cells)
        if cell
    ]
    return "\n".join(
        [f"HTML table {table_index} data row {row_index}", *fields]
    )


def _structured_mail_html_blocks(
    html_text: str,
    *,
    role_prefix: str,
) -> list[dict[str, Any]]:
    raw = str(html_text or "")
    if not raw:
        return []
    raw_sha256 = hashlib.sha256(raw.encode("utf-8")).hexdigest()
    narrative, tables = read_mail_body(raw)
    blocks: list[dict[str, Any]] = [
        {
            "role": f"{role_prefix}:raw_html_audit",
            "text": raw,
            "prompt_visible": False,
            "transform": "mail_html_table_rows.v1",
            "raw_sha256": raw_sha256,
        }
    ]
    if narrative:
        blocks.append(
            {
                "role": f"{role_prefix}:narrative",
                "text": narrative,
                "derived_from_sha256": raw_sha256,
            }
        )
    for table_index, rows in enumerate(tables, start=1):
        if not rows:
            continue
        headers = rows[0]
        blocks.append(
            {
                "role": f"{role_prefix}:table:{table_index:03d}:header",
                "text": "\n".join(
                    [
                        f"HTML table {table_index} header",
                        *[
                            f"column_{index + 1}: {cell}"
                            for index, cell in enumerate(headers)
                        ],
                    ]
                ),
                "derived_from_sha256": raw_sha256,
                "html_table_index": table_index,
                "html_row_index": 0,
            }
        )
        for row_index, cells in enumerate(rows[1:], start=1):
            blocks.append(
                {
                    "role": (
                        f"{role_prefix}:table:{table_index:03d}:"
                        f"row:{row_index:04d}"
                    ),
                    "text": _html_table_row_text(
                        table_index=table_index,
                        row_index=row_index,
                        headers=headers,
                        cells=cells,
                    ),
                    "derived_from_sha256": raw_sha256,
                    "html_table_index": table_index,
                    "html_row_index": row_index,
                }
            )
    return blocks


def _mail_body_blocks(
    *,
    body_text: str | None,
    body_html: str | None,
    role_prefix: str,
) -> list[dict[str, Any]]:
    blocks: list[dict[str, Any]] = []
    seen_html_hashes: set[str] = set()
    for role, raw_value in (
        ("body_text", body_text),
        ("body_html", body_html),
    ):
        raw = str(raw_value or "")
        if not raw:
            continue
        if _HTML_MARKUP_RE.search(raw) is None:
            blocks.append(
                {"role": f"{role_prefix}:{role}", "text": raw}
            )
            continue
        raw_hash = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if raw_hash in seen_html_hashes:
            continue
        seen_html_hashes.add(raw_hash)
        blocks.extend(
            _structured_mail_html_blocks(
                raw,
                role_prefix=f"{role_prefix}:{role}",
            )
        )
    return blocks


def _mail_prompt_identity(value: Any) -> str:
    """Return a conservative identity for exact semantic-text duplicates."""

    normalized = unicodedata.normalize("NFKC", str(value or ""))
    normalized = re.sub(r"\s+", " ", normalized).strip()
    if not normalized:
        return ""
    return hashlib.sha256(normalized.encode("utf-8")).hexdigest()


def _deduplicate_mail_prompt_blocks(
    blocks: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Keep every source block while exposing exact content only once.

    Outlook frequently repeats the same table in body_text, body_html and
    every quoted thread message. Prefer the current message's representation:
    a historical copy must not demote current evidence to context-only. Other
    exact copies remain hashed, ordered audit parts without multiplying windows.
    """

    output: list[dict[str, Any]] = []
    preferred_index_by_identity: dict[str, int] = {}
    for index, block in enumerate(blocks):
        if block.get("prompt_visible") is False:
            continue
        identity = _mail_prompt_identity(block.get("text"))
        if not identity:
            continue
        preferred_index = preferred_index_by_identity.get(identity)
        if preferred_index is None or (
            str(block.get("role") or "").startswith("current:")
            and not str(blocks[preferred_index].get("role") or "").startswith("current:")
        ):
            preferred_index_by_identity[identity] = index

    for index, raw_block in enumerate(blocks):
        block = dict(raw_block)
        if block.get("prompt_visible") is False:
            output.append(block)
            continue
        identity = _mail_prompt_identity(block.get("text"))
        if not identity:
            output.append(block)
            continue
        block["prompt_identity_sha256"] = identity
        preferred_index = preferred_index_by_identity[identity]
        if index != preferred_index:
            block["prompt_visible"] = False
            block["duplicate_of_role"] = str(blocks[preferred_index].get("role") or "")
        output.append(block)
    return output


def _attachment_path(attachment: MailAttachmentRecord) -> Path | None:
    for raw in (attachment.artifact_path, attachment.source_saved_path):
        text = str(raw or "").strip()
        if not text:
            continue
        path = Path(text).expanduser()
        if path.is_file():
            return path
    return None


def _attachment_metadata(attachment: MailAttachmentRecord) -> dict[str, Any]:
    return {
        "attachment_ref": f"mail-attachment:{attachment.id}",
        "attachment_id": attachment.id,
        "name": attachment.attachment_name,
        "content_type": attachment.content_type,
        "size": attachment.attachment_size,
        "evidence_type": attachment.evidence_type,
        "sha256": attachment.sha256,
        "download_status": attachment.download_status,
        "preview_status": attachment.preview_status,
    }


def mail_received_order(mail: MailRecord) -> tuple[Any, ...]:
    """收到时刻先后（没有时刻的排最前），同一时刻按邮件号。"""
    return (mail.received_at is not None, mail.received_at or utc_now(), int(mail.id))


async def mail_evidence_peer_ids(message: MailRecord) -> list[int]:
    """同客户、同会话的其他邮件；原信由调用方单独作为当前证据。"""
    if not message.conversation_id:
        return []
    return [
        mail.id for mail in await mail_store.list_mails(with_body=False)
        if mail.customer_key == message.customer_key
        and mail.conversation_id == message.conversation_id
        and mail.id != message.id
    ]


async def build_mail_evidence_manifest(
    *,
    message: MailRecord,
    agent_name: str,
    scope: str,
    direction: tuple[str, str],
) -> SourceManifestV1:
    source_ref = f"mail:{message.id}"
    received_at = (
        message.received_at.isoformat()
        if message.received_at is not None
        else None
    )
    direction_value, direction_label = direction
    text_blocks: list[dict[str, Any]] = [
        {"role": "current_subject", "text": message.subject or ""},
        {
            "role": "current_direction",
            "text": f"direction={direction_value}; label={direction_label}",
        },
    ]
    body_blocks: list[dict[str, Any]] = []
    peer_ids = await mail_evidence_peer_ids(message)
    peers = await mail_store.get_mails(peer_ids) if peer_ids else {}
    for row in sorted(peers.values(), key=mail_received_order):
        prefix = f"thread_message:{row.id}:context_only"
        body_blocks.append(
            {"role": f"{prefix}:subject", "text": row.subject or ""}
        )
        body_blocks.extend(
            _mail_body_blocks(
                body_text=row.body_text,
                body_html=row.body_html,
                role_prefix=prefix,
            )
        )
    body_blocks.extend(
        _mail_body_blocks(
            body_text=message.body_text,
            body_html=message.body_html,
            role_prefix="current",
        )
    )
    text_blocks.extend(_deduplicate_mail_prompt_blocks(body_blocks))
    media: list[dict[str, Any]] = []
    attachment_refs: list[str] = []
    attachments = sorted(message.attachments, key=lambda item: item.id)
    for attachment in attachments:
        metadata = _attachment_metadata(attachment)
        attachment_ref = str(metadata["attachment_ref"])
        attachment_refs.append(attachment_ref)
        path = _attachment_path(attachment)
        if path is None:
            preview_text, preview_metadata = "", {"preview_status": "attachment_file_unavailable"}
        else:
            preview_text, preview_metadata = read_source_file(path, filename=attachment.attachment_name)
        if preview_text:
            text_blocks.append(
                {
                    "role": f"attachment_preview:{attachment_ref}",
                    "text": preview_text,
                }
            )
        media.append(
            {
                "kind": preview_metadata.get("media_kind", "attachment"),
                "path": str(path) if path is not None else None,
                "mime_type": attachment.content_type,
                **metadata,
                **preview_metadata,
                "role": attachment_ref,
            }
        )
    business_date = (
        message.received_at.date().isoformat()
        if message.received_at is not None
        else utc_now().date().isoformat()
    )
    return build_source_manifest(
        agent_name=agent_name,
        business_date=business_date,
        scope=scope,
        source_events=[
            {
                "source_ref": source_ref,
                "source_kind": "mail",
                "sender": message.from_email,
                "occurred_at": received_at,
                "context": {
                    "message_id": message.id,
                    "source_message_id": message.external_message_id,
                    "subject": message.subject,
                    "sender": message.from_email,
                    "received_at": received_at,
                    "conversation_id": message.conversation_id,
                    "folder": message.folder,
                    "mail_direction": direction_value,
                    "mail_direction_label": direction_label,
                    "attachment_refs": attachment_refs,
                },
                "text_blocks": text_blocks,
                "media": media,
            }
        ],
    )
