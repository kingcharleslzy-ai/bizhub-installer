"""Single-source typed contracts for the attendance import chain."""

from __future__ import annotations

import hashlib
import json
from dataclasses import asdict, dataclass
from typing import Any


CONTRACT_SCHEMA_VERSION = "attendance-import.v1"


def canonical_digest(payload: Any) -> str:
    encoded = json.dumps(
        payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


@dataclass(frozen=True)
class AttendanceRecordCandidate:
    attendance_date: str
    row_index: int
    employee_name: str
    employee_no: str
    employee_key: str
    department: str
    rule_name: str
    shift_name: str
    scheduled_start_time: str
    scheduled_end_time: str
    check_in_time: str
    check_out_time: str
    attendance_result: str
    pay_hours: str | None
    late_minutes: int
    early_leave_minutes: int
    leave_hours: str | None
    leave_type: str
    morning_late_minutes: int
    raw: dict[str, str]

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AttendanceImportCandidate:
    source_file_path: str
    source_file_sha256: str
    attendance_date: str
    source_row_count: int
    skipped_excluded_count: int
    records: tuple[AttendanceRecordCandidate, ...]

    @property
    def row_count(self) -> int:
        return len(self.records)

    @property
    def candidate_digest(self) -> str:
        return canonical_digest(self.to_dict(include_digest=False))

    def to_dict(self, *, include_digest: bool = True) -> dict[str, Any]:
        payload = {
            "source_file_path": self.source_file_path,
            "source_file_sha256": self.source_file_sha256,
            "attendance_date": self.attendance_date,
            "row_count": self.row_count,
            "source_row_count": self.source_row_count,
            "skipped_excluded_count": self.skipped_excluded_count,
            "records": [record.to_dict() for record in self.records],
        }
        if include_digest:
            payload["candidate_digest"] = self.candidate_digest
        return payload


@dataclass(frozen=True)
class AttendanceImportPlanItem:
    candidate: AttendanceImportCandidate
    already_imported: bool

    def to_dict(self, *, include_records: bool = False) -> dict[str, Any]:
        candidate = self.candidate
        payload = {
            "path": candidate.source_file_path,
            "sha256": candidate.source_file_sha256,
            "attendance_date": candidate.attendance_date,
            "row_count": candidate.row_count,
            "source_row_count": candidate.source_row_count,
            "skipped_excluded_count": candidate.skipped_excluded_count,
            "candidate_digest": candidate.candidate_digest,
            "already_imported": self.already_imported,
            "inserted": {"batches": 0, "records": 0},
        }
        if include_records:
            payload["records"] = [record.to_dict() for record in candidate.records]
        return payload


@dataclass(frozen=True)
class AttendanceImportPreview:
    items: tuple[AttendanceImportPlanItem, ...]
    since_date: str | None = None
    until_date: str | None = None

    @property
    def preview_digest(self) -> str:
        return canonical_digest({
            "schema_version": CONTRACT_SCHEMA_VERSION,
            "items": [
                {
                    "candidate_digest": item.candidate.candidate_digest,
                    "already_imported": item.already_imported,
                }
                for item in self.items
            ],
            "since_date": self.since_date,
            "until_date": self.until_date,
        })

    def to_dict(self, *, include_records: bool = False) -> dict[str, Any]:
        return {
            "schema_version": CONTRACT_SCHEMA_VERSION,
            "preview_digest": self.preview_digest,
            "file_count": len(self.items),
            "since_date": self.since_date,
            "until_date": self.until_date,
            "files": [item.to_dict(include_records=include_records) for item in self.items],
        }
