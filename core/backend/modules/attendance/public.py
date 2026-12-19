"""Stable public API for the attendance module."""

from __future__ import annotations

from datetime import date
from pathlib import Path
from typing import Any

from .contracts import AttendanceImportPreview
from .deli_adapter import parse_attendance_file
from .owner import (
    AttendanceOwnerError,
    apply_preview,
    attendance_module_is_enabled,
    module_health,
    preview_paths,
    require_attendance_module_enabled,
    run_preview,
)


def module_is_enabled() -> bool:
    """Return the build-time Profile decision without creating a second switch."""

    return attendance_module_is_enabled()


def import_paths(
    paths: list[Path],
    *,
    apply: bool = False,
    since_date: date | None = None,
    until_date: date | None = None,
) -> dict[str, Any]:
    require_attendance_module_enabled()
    preview = preview_paths(paths, since_date=since_date, until_date=until_date)
    return run_preview(preview, apply=apply)


def build_morning_attendance_brief(*args, **kwargs):
    from .supervisor_attendance_brief_service import build_morning_attendance_brief as build

    return build(*args, **kwargs)


def build_morning_attendance_brief_result(*args, **kwargs):
    from .supervisor_attendance_brief_service import (
        build_morning_attendance_brief_result as build_result,
    )

    return build_result(*args, **kwargs)


def supervisor_policy_contribution():
    """Contribute the attendance morning-brief slots to the on-duty policy shell."""
    from .supervisor_policy import supervisor_policy_contribution as provide

    return provide()


async def ensure_morning_attendance_followup(*args, **kwargs):
    """Formal ``attendance.morning-followup`` job entrypoint."""
    from .morning_followup_job import ensure_morning_attendance_followup as run

    return await run(*args, **kwargs)


__all__ = [
    "AttendanceOwnerError",
    "AttendanceImportPreview",
    "apply_preview",
    "import_paths",
    "module_health",
    "module_is_enabled",
    "parse_attendance_file",
    "preview_paths",
    "require_attendance_module_enabled",
    "build_morning_attendance_brief",
    "build_morning_attendance_brief_result",
    "supervisor_policy_contribution",
    "ensure_morning_attendance_followup",
]


def external_sync_contribution():
    """Contribute this module's external-sync source to the operations shell."""
    from .external_sync import external_sync_contribution as provide

    return provide()


__all__.append("external_sync_contribution")
