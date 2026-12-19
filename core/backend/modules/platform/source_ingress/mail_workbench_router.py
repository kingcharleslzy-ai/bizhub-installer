"""平台邮件附件接口：附件原件和表格预览（列表、详情、审核旧入口已删，#4022）。"""

from __future__ import annotations

import mimetypes
from io import BytesIO
from pathlib import Path
from tempfile import TemporaryDirectory
from urllib.parse import quote

from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import Response
from fastapi.security import HTTPAuthorizationCredentials, HTTPBearer

from .mail_channel_profile import mail_channel_profile
from backend.modules.platform.evidence.public import (
    browser_image_media_type,
    build_workbook_preview,
    evidence_file_reader,
    find_mail_attachment_file,
    media_delivery_policy,
    prepare_browser_preview,
    read_evidence_file,
    verify_mail_attachment_content,
)
from backend.routers.auth import require_media_auth_from_request
from . import mail_store



def _require_mail_channel_enabled() -> None:
    profile = mail_channel_profile()
    if profile is None:
        raise HTTPException(404, "本企业没有邮件功能")
    profile.require_enabled()


_module_dependencies = [Depends(_require_mail_channel_enabled)]
router = APIRouter(
    prefix="/api/mail-workbench",
    tags=["mail-workbench"],
    dependencies=_module_dependencies,
)
image_router = APIRouter(
    prefix="/api/mail-workbench",
    tags=["mail-workbench"],
    dependencies=_module_dependencies,
)
_security = HTTPBearer(auto_error=False)


async def _read_attachment(
    attachment_id: int,
    request: Request,
    cred: HTTPAuthorizationCredentials | None,
) -> tuple[mail_store.MailAttachmentRecord, str, bytes]:
    await require_media_auth_from_request(
        request=request,
        cred=cred,
        required_permissions=("messages.review",),
    )
    async with evidence_file_reader(request) as erp:
        found = await mail_store.attachment_source(erp, attachment_id)
        if found is None:
            raise HTTPException(404, "Mail attachment not found")
        mail, attachment, original_name = found
        file = await erp.get("File", original_name, live=True) if original_name else (
            await find_mail_attachment_file(erp, mail, attachment)
        )
        if file is None:
            raise HTTPException(404, "Mail attachment file not found")
        content = await read_evidence_file(erp, file)
    if not verify_mail_attachment_content(attachment, content):
        raise HTTPException(409, "邮件附件与来源登记的校验码不一致")
    return attachment, attachment.attachment_name or file["file_name"], content


def _workbook_preview(filename: str, content: bytes):
    suffix = Path(filename).suffix.lower()
    if suffix not in {".xlsx", ".xlsm"}:
        raise ValueError("该附件不是可预览的 Excel 工作簿")
    with TemporaryDirectory() as directory:
        workbook = Path(directory) / f"workbook{suffix}"
        workbook.write_bytes(content)
        return {**build_workbook_preview(workbook), "filename": filename}


@image_router.get("/attachments/{attachment_id}/content", summary="获取邮件附件原图/原文件")
async def get_mail_attachment_content(
    attachment_id: int,
    request: Request,
    preview: bool = Query(False),
    cred: HTTPAuthorizationCredentials | None = Depends(_security),
):
    attachment, filename, content = await _read_attachment(attachment_id, request, cred)
    policy = media_delivery_policy(filename, attachment.content_type)
    image_type = await run_in_threadpool(browser_image_media_type, BytesIO(content)) if preview else None
    if image_type:
        image_policy = media_delivery_policy(f"preview{mimetypes.guess_extension(image_type) or ''}", image_type)
        if image_policy.mode == "native":
            thumbnail, preview_type, resized = await run_in_threadpool(prepare_browser_preview, content, image_type)
            preview_policy = media_delivery_policy(f"preview{mimetypes.guess_extension(preview_type) or ''}", preview_type)
            return Response(thumbnail, media_type=preview_type, headers={
                **preview_policy.headers,
                "X-BizHub-Original-Media-Policy": policy.mode,
                "X-Image-Thumbnail": str(resized).lower(),
            })
    disposition = f"{policy.disposition}; filename*=UTF-8''{quote(filename, safe='')}"
    return Response(content, media_type=policy.media_type, headers={
        **policy.headers, "Content-Disposition": disposition, "X-Accel-Buffering": "no",
    })


@image_router.get("/attachments/{attachment_id}/workbook-preview", summary="按原行列和标色预览邮件 Excel 附件")
async def get_mail_attachment_workbook_preview(
    attachment_id: int,
    request: Request,
    cred: HTTPAuthorizationCredentials | None = Depends(_security),
):
    _attachment, filename, content = await _read_attachment(attachment_id, request, cred)
    try:
        return await run_in_threadpool(_workbook_preview, filename, content)
    except ValueError as exc:
        raise HTTPException(400, str(exc)) from exc
