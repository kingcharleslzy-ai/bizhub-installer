"""The only writer for formal attendance: Deli exports go to ERPNext through the common ledger entry."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from .contracts import AttendanceImportPlanItem, AttendanceImportPreview
from .deli_adapter import collect_paths, parse_candidate, source_sha256


MODULE_ID = "attendance"
OWNER_REF = f"{MODULE_ID}:owner"
SOURCE_LABEL = "Deli attendance daily Excel export"


class AttendanceOwnerError(RuntimeError):
    def __init__(self, code: str, message: str):
        super().__init__(f"{code}: {message}")
        self.code = code
        self.message = message


def attendance_module_is_enabled() -> bool:
    """Profile 启用了考勤、且企业配置了考勤规则才算启用；没配置不套用任何默认名单。"""

    from backend.architecture.profile_registry import get_runtime_registry

    from .attendance_policy import configured_attendance_policy

    return any(
        item.get("module_id") == MODULE_ID
        for item in get_runtime_registry().payload.get("modules", [])
    ) and configured_attendance_policy() is not None


def require_attendance_module_enabled() -> None:
    if not attendance_module_is_enabled():
        raise AttendanceOwnerError(
            "attendance_module_disabled",
            f"{MODULE_ID} is not enabled or has no attendance policy configured",
        )


def preview_paths(
    paths: list[Path],
    *,
    since_date: date | None = None,
    until_date: date | None = None,
) -> AttendanceImportPreview:
    """读出候选原表；哪份已经办过由 ERPNext 的只预览回答（``import_erpnext(apply=False)``）。"""

    files = collect_paths(paths, since_date=since_date, until_date=until_date)
    return AttendanceImportPreview(
        items=tuple(AttendanceImportPlanItem(parse_candidate(path), False) for path in files),
        since_date=since_date.isoformat() if since_date else None,
        until_date=until_date.isoformat() if until_date else None,
    )


def _verify_preview_sources(preview: AttendanceImportPreview) -> None:
    for item in preview.items:
        candidate = item.candidate
        path = Path(candidate.source_file_path)
        if not path.is_file():
            raise AttendanceOwnerError(
                "attendance_source_content_drift",
                f"source file disappeared after preview: {path}",
            )
        if source_sha256(path) != candidate.source_file_sha256:
            raise AttendanceOwnerError(
                "attendance_source_content_drift",
                f"source file changed after preview: {path}",
            )


def run_preview(preview: AttendanceImportPreview, *, apply: bool) -> dict[str, Any]:
    """预览（只算不存）或执行，执行结果里带 ERPNext 回读。"""

    from asyncio import run

    from .erpnext_records import import_erpnext

    if apply:
        require_attendance_module_enabled()
        _verify_preview_sources(preview)
    return run(import_erpnext(preview, apply=apply))


def apply_preview(preview: AttendanceImportPreview) -> dict[str, Any]:
    return run_preview(preview, apply=True)


def module_health() -> dict[str, Any]:
    return {"module_id": MODULE_ID, "status": "ok", "writer_count": 1, "target": "ERPNext"}
