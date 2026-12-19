"""Resolve explicitly linked managed business evidence inside bounded roots."""

from __future__ import annotations

from contextlib import asynccontextmanager
from dataclasses import dataclass
import hashlib
import io
import zipfile
import zlib
import json
import mimetypes
from pathlib import Path, PurePosixPath

from backend.config import settings
from backend.kernel.runtime.public import (
    repository_root,
    resolve_runtime_path,
    stable_runtime_data_root,
)


_REPO_ROOT = repository_root()


class BusinessEvidenceMediaError(ValueError):
    pass


def managed_sales_evidence_roots() -> tuple[Path, ...]:
    runtime_data_root = stable_runtime_data_root(
        repo_root=_REPO_ROOT,
        live_media_cache_root=settings.live_media_cache_root,
    )
    roots: list[Path] = []
    for raw_root in (
        runtime_data_root / "manual-sales-evidence",
        _REPO_ROOT / "data" / "manual-sales-evidence",
    ):
        root = resolve_runtime_path(
            raw_root,
            repo_root=_REPO_ROOT,
            data_root=runtime_data_root,
        )
        if root not in roots:
            roots.append(root)
    return tuple(roots)


def normalize_managed_sales_storage_key(value: str) -> str:
    normalized = str(value or "").strip().replace("\\", "/").lstrip("/")
    parts = PurePosixPath(normalized).parts
    if (
        not normalized
        or not parts
        or any(part in {"", ".", ".."} for part in parts)
    ):
        raise BusinessEvidenceMediaError("销售补录资料 storage_key 无效")
    return "/".join(parts)


def resolve_managed_sales_storage_key(storage_key: str) -> Path:
    normalized = normalize_managed_sales_storage_key(storage_key)
    for configured_root in managed_sales_evidence_roots():
        try:
            root = configured_root.resolve()
        except OSError:
            continue
        candidate = root.joinpath(*PurePosixPath(normalized).parts)
        try:
            resolved = candidate.resolve()
        except OSError:
            continue
        if (resolved == root or root in resolved.parents) and resolved.is_file():
            return resolved
    raise BusinessEvidenceMediaError("销售补录资料原文件不存在")


@asynccontextmanager
async def evidence_file_reader(request):
    """Read private evidence as the caller, including Frappe's parent document checks."""
    from fastapi import HTTPException

    from backend.architecture.profile_registry import get_runtime_registry
    from backend.routers.auth import _erpnext_credential, _erpnext_http

    credential = _erpnext_credential(request.headers, request.cookies)
    if credential is None:
        raise HTTPException(401, "请先登录再查看原件")
    # The operations module provides the configured ERP client through its composition capability.
    resolve = get_runtime_registry().resolve_capability
    client_type = resolve("platform.operations.composition", "ErpClient")
    ledger_error = resolve("platform.operations.composition", "LedgerError")
    unavailable = resolve("platform.operations.composition", "LedgerUnavailable")
    async with _erpnext_http(credential.headers()) as http:
        try:
            yield client_type(client=http)
        except unavailable as exc:
            raise HTTPException(503, "暂时无法读取原件") from exc
        except ledger_error as exc:
            status = exc.status_code if exc.status_code in (401, 403, 404) else 502
            raise HTTPException(status, "无法读取该资料") from exc
        except BusinessEvidenceMediaError as exc:
            raise HTTPException(404, str(exc)) from exc


def _private_file_url(file):
    url = str(file.get("file_url") or "")
    if (not file.get("is_private") or not url.startswith("/private/files/")
            or ".." in PurePosixPath(url).parts or "\\" in url):
        raise BusinessEvidenceMediaError("资料没有私有原件")
    return url


async def read_evidence_file(erp, file):
    content = await erp.read_private_file(_private_file_url(file))
    if content is None:
        raise BusinessEvidenceMediaError("原文件不存在")
    expected = file.get("source_sha256")
    if expected and hashlib.sha256(content).hexdigest() != expected:
        raise BusinessEvidenceMediaError("文件内容与来源登记的指纹不符")
    return content


async def document_original_files(erp, doctype, name):
    """Match the desktop originals list, excluding the migration's JSON envelopes."""
    return await erp.list("File", fields=["name", "file_name", "file_url", "content_hash", "is_private"],
                          filters=[["attached_to_doctype", "=", doctype], ["attached_to_name", "=", name],
                                   ["is_private", "=", 1], ["is_folder", "=", 0],
                                   ["file_name", "not like", "legacy-%.json"],
                                   ["file_url", "not like", "%-source-file.json"]], live=True)


def match_message_original(message, files):
    """Resolve a legacy single-picture link in the order recorded on its Communication."""
    for path in message.image_paths:
        name = PurePosixPath(path.replace("\\", "/")).name
        matches = {row["file_url"]: row for row in files if row["file_name"] == name}
        if not matches:
            continue
        if len(matches) != 1:
            raise BusinessEvidenceMediaError("同一消息内有多个同名原件")
        hashes = {row["sha256"] for row in message.media if row.get("path") == path and row.get("sha256")}
        if len(hashes) > 1:
            raise BusinessEvidenceMediaError("来源消息登记了互相冲突的原件指纹")
        return {**next(iter(matches.values())), "source_sha256": next(iter(hashes), None)}
    return None


async def attached_originals(erp, table, parents):
    """Read original rows of one table on an exact set of native documents."""
    keys = set()
    for doctype in {kind for kind, _ in parents}:
        names = sorted({name for kind, name in parents if kind == doctype})
        files = await erp.list("File", fields=["bizhub_source_key"], filters=[
            ["attached_to_doctype", "=", doctype], ["attached_to_name", "in", names],
            ["bizhub_source_key", "like", f"opening:{table}:%"], ["is_private", "=", 1]], live=True)
        keys.update(file["bizhub_source_key"].rsplit(":", 1)[-1] for file in files)
    return list((await archived_originals(erp, table, keys)).values())


async def read_archived_source(erp, table, identity):
    identity = f"{table}:{identity}"
    key = f"opening:{identity}"
    archives = await erp.list("File", fields=["name", "file_url", "is_private"],
                              filters=[["bizhub_source_key", "=", key], ["is_private", "=", 1]], live=True)
    if len(archives) != 1:
        raise BusinessEvidenceMediaError("原件的来源记录不存在或不唯一")
    archive = archives[0]
    content = await read_evidence_file(erp, archive)
    return archive, _archived_original(content, identity)


def _archived_original(content, identity, *, with_entry=False):
    key = f"opening:{identity}"
    try:
        data = json.loads(content)
    except (UnicodeDecodeError, ValueError) as exc:
        raise BusinessEvidenceMediaError("原件来源记录无法解析") from exc
    if not isinstance(data, dict) or data.get("key") != key:
        raise BusinessEvidenceMediaError("原件来源记录与旧编号不符")
    original_identity = identity.removesuffix(":no-change") if with_entry else identity
    rows = [row["original"] for row in data.get("sources", ()) if isinstance(row, dict)
            and row.get("key") == original_identity and isinstance(row.get("original"), dict)]
    if len(rows) != 1:
        raise BusinessEvidenceMediaError("原件来源记录与旧编号不符")
    return (rows[0], data["entry"], data["sources"]) if with_entry else rows[0]


async def archived_originals(erp, table, identities, *, with_entry=False):
    """Read each unique registered source with the same checks as a single archive."""
    keys = {f"opening:{table}:{ident}": f"{table}:{ident}" for ident in identities}
    if not keys:
        return {}
    files = await erp.list("File", fields=["name", "file_name", "file_url", "is_private", "content_hash", "bizhub_source_key"],
                           filters=[["is_private", "=", 1], ["bizhub_source_key", "in", sorted(keys)]], live=True)
    if len(files) != len(keys) or {row["bizhub_source_key"] for row in files} != keys.keys():
        raise BusinessEvidenceMediaError("原件的来源记录不存在或不唯一")
    result = {}
    for row in files:
        _private_file_url(row)
        if not row.get("content_hash"):
            key = row["bizhub_source_key"]
            result[key] = _archived_original(await read_evidence_file(erp, row), keys[key], with_entry=with_entry)
    files = [row for row in files if row.get("content_hash")]
    for offset in range(0, len(files), 32):
        group = files[offset:offset + 32]
        content = await erp.read_file_bundle([row["name"] for row in group])
        originals = {}
        try:
            with zipfile.ZipFile(io.BytesIO(content)) as bundle:
                for member in bundle.infolist():
                    raw = bundle.read(member)
                    originals[member.filename, hashlib.md5(raw, usedforsecurity=False).hexdigest()] = raw
        except (zipfile.BadZipFile, zlib.error, EOFError) as exc:
            raise BusinessEvidenceMediaError("原件压缩包损坏或不完整") from exc
        for row in group:
            raw = originals.get((row["file_name"], row["content_hash"]))
            if raw is None:
                raise BusinessEvidenceMediaError("原文件缺失或与登记的指纹不符")
            key = row["bizhub_source_key"]
            result[key] = _archived_original(raw, keys[key], with_entry=with_entry)
    return result


async def resolve_managed_business_evidence_asset(erp, *, asset_id: int) -> tuple[bytes, str, str]:
    archive, asset = await read_archived_source(erp, "business_evidence_assets", int(asset_id))
    if asset.get("id") != asset_id or asset.get("asset_kind") != "managed_upload":
        raise BusinessEvidenceMediaError("该资料不是对应的补录原件")
    files = await document_original_files(erp, "File", archive["name"])
    if len(files) != 1:
        raise BusinessEvidenceMediaError("补录原件不存在或不唯一")
    content = await read_evidence_file(erp, files[0])
    if asset.get("content_sha256") and hashlib.sha256(content).hexdigest() != asset["content_sha256"]:
        raise BusinessEvidenceMediaError("补录资料与登记的原件指纹不符")
    filename = asset.get("filename") or files[0]["file_name"]
    return content, filename, asset.get("media_type") or mimetypes.guess_type(filename)[0] or "application/octet-stream"


_NATIVE_MEDIA_TYPES = frozenset({
    "application/pdf", "image/jpeg", "image/png", "image/gif", "image/webp",
    "image/bmp", "image/tiff", "image/avif",
})
_RENDERER_MEDIA_TYPES = frozenset({
    "application/rtf", "text/rtf", "application/msword", "application/vnd.ms-excel", "application/vnd.ms-powerpoint",
    "application/vnd.openxmlformats-officedocument.wordprocessingml.document",
    "application/vnd.openxmlformats-officedocument.spreadsheetml.sheet",
    "application/vnd.openxmlformats-officedocument.presentationml.presentation",
    "application/vnd.oasis.opendocument.text", "application/vnd.oasis.opendocument.spreadsheet",
    "application/vnd.oasis.opendocument.presentation",
})


@dataclass(frozen=True)
class MediaDeliveryPolicy:
    mode: str
    media_type: str

    @property
    def disposition(self) -> str:
        return "inline" if self.mode == "native" else "attachment"

    @property
    def headers(self) -> dict[str, str]:
        headers = {"X-BizHub-Media-Policy": self.mode, "X-Content-Type-Options": "nosniff", "Cache-Control": "no-store"}
        if self.mode == "native":
            headers["X-BizHub-Native-Media-Type"] = self.media_type
        if self.mode == "download":
            headers["Content-Security-Policy"] = "sandbox; default-src 'none'"
        return headers


def media_delivery_policy(filename: str, source_media_type: str | None = None, *, upstream_mode: str | None = None) -> MediaDeliveryPolicy:
    """Untrusted names and MIME are hints; only coherent supported types preview.

    Generic transport MIME is an absent hint. Unknown/no-extension names and
    every unsupported or conflicting specific MIME fail closed to download.
    Office bytes retain their type for the existing controlled renderers.
    """
    # A restricted upstream decision must survive its octet-stream transport.
    if upstream_mode == "download":
        return MediaDeliveryPolicy("download", "application/octet-stream")
    candidate = mimetypes.guess_type(filename)[0]
    source = str(source_media_type or "").split(";", 1)[0].strip().lower()
    if source in {"", "application/octet-stream", "binary/octet-stream"}:
        source = ""
    if candidate in {"application/rtf", "text/rtf"} and source in {"application/rtf", "text/rtf"}:
        source = candidate
    if candidate and (not source or source == candidate):
        if candidate in _NATIVE_MEDIA_TYPES:
            return MediaDeliveryPolicy("native", candidate)
        if candidate in _RENDERER_MEDIA_TYPES:
            return MediaDeliveryPolicy("renderer", candidate)
    return MediaDeliveryPolicy("download", "application/octet-stream")
