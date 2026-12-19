"""Resolve incoming mail files and the originals indexed in ERPNext."""

from __future__ import annotations

import hashlib
from collections.abc import Iterable
from pathlib import Path
from typing import Any


def resolve_mail_attachment_path(attachment: Any) -> Path | None:
    for raw in (attachment.artifact_path, attachment.source_saved_path):
        if not raw:
            continue
        path = Path(raw)
        if path.exists() and path.is_file():
            return path
    return None


async def _mail_files_by_message(erp, mail_names: set[str]) -> dict[str, list[dict[str, Any]]]:
    if not mail_names:
        return {}
    files = await erp.list(
        "File",
        fields=["name", "file_name", "file_url", "file_size", "attached_to_name", "is_private"],
        filters=[
            ["attached_to_doctype", "=", "Communication"],
            ["attached_to_name", "in", sorted(mail_names)],
            ["is_private", "=", 1],
            ["is_folder", "=", 0],
        ],
        live=True,
    )
    by_message: dict[str, list[dict[str, Any]]] = {}
    for file in files:
        if file.get("file_url"):
            by_message.setdefault(file["attached_to_name"], []).append(file)
    return by_message


def _matching_mail_attachment_file(
    attachment: Any, files: list[dict[str, Any]],
) -> dict[str, Any] | None:
    for file in files:
        if attachment.file_name and file["name"] == attachment.file_name:
            return file

    # Match the mirrored location within this exact mail without opening local files.
    source_paths = [path for path in (attachment.artifact_path, attachment.source_saved_path) if path]
    indexed: dict[str, dict[str, Any]] = {}
    for file in files:
        url = file["file_url"]
        relative = url.removeprefix("/private/files/legacy/media/")
        if relative != url and any(source.endswith(f"/{relative}") for source in source_paths):
            indexed[url] = file
    if len(indexed) == 1:
        return next(iter(indexed.values()))
    if indexed or not attachment.attachment_name or not attachment.sha256:
        return None
    # One original name plus the SHA-256 lets the caller verify the candidate's bytes.
    by_url = {file["file_url"]: file for file in files if file["file_name"] == attachment.attachment_name}
    return next(iter(by_url.values())) if len(by_url) == 1 else None


async def find_mail_attachment_file(erp, mail: Any, attachment: Any) -> dict[str, Any] | None:
    """Resolve an existing private File attached to this exact Communication."""
    if not mail.name or mail.id != attachment.mail_message_id:
        return None
    by_message = await _mail_files_by_message(erp, {mail.name})
    return _matching_mail_attachment_file(attachment, by_message.get(mail.name, []))


async def find_mail_attachment_files(erp, mails: Iterable[Any]) -> dict[int, dict[str, Any]]:
    """Resolve attachment locations for a page of mail without per-mail requests."""
    with_attachments = [mail for mail in mails if mail.name and mail.attachments]
    by_message = await _mail_files_by_message(erp, {mail.name for mail in with_attachments})
    return {
        attachment.id: file
        for mail in with_attachments
        for attachment in mail.attachments
        if (file := _matching_mail_attachment_file(attachment, by_message.get(mail.name, []))) is not None
    }


def verify_mail_attachment_content(attachment: Any, content: bytes) -> bool:
    return not attachment.sha256 or hashlib.sha256(content).hexdigest() == attachment.sha256.lower()
