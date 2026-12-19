from __future__ import annotations

from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Iterable, Mapping


BUSINESS_WRITE_OWNERSHIP_SCHEMA_VERSION = "bizhub-business-write-ownership.v2"


@dataclass(frozen=True)
class BusinessWriteOwner:
    record_type: str
    domain: str
    canonical_writer: str
    auto_write_enabled: bool
    allowed_auto_entrypoints: tuple[str, ...]
    allowed_review_entrypoint: str
    business_fact_tables: tuple[str, ...]
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "record_type": self.record_type,
            "domain": self.domain,
            "canonical_writer": self.canonical_writer,
            "auto_write_enabled": self.auto_write_enabled,
            "allowed_auto_entrypoints": list(self.allowed_auto_entrypoints),
            "allowed_review_entrypoint": self.allowed_review_entrypoint,
            "business_fact_tables": list(self.business_fact_tables),
            "notes": self.notes,
        }


@dataclass(frozen=True)
class BusinessWriteOwnership:
    """An explicitly assembled, immutable directory of existing Writers."""

    owners: tuple[BusinessWriteOwner, ...]
    by_record_type: Mapping[str, BusinessWriteOwner]


REVIEW_ONLY_ENTRYPOINT = (
    "backend/modules/platform/agent_runtime/business_agent_manual_review.py:"
    "apply_business_agent_review_edit"
)


class BusinessWriteOwnershipRegistryError(RuntimeError):
    """A selected module's Writer description is invalid or ambiguous."""


def _owner_issues(owner: BusinessWriteOwner) -> list[str]:
    issues: list[str] = []
    if not owner.canonical_writer:
        issues.append(f"{owner.record_type}: missing canonical_writer")
    if not owner.allowed_review_entrypoint:
        issues.append(f"{owner.record_type}: missing review entrypoint")
    if owner.auto_write_enabled and not owner.allowed_auto_entrypoints:
        issues.append(f"{owner.record_type}: missing auto entrypoint")
    if not owner.auto_write_enabled and owner.allowed_auto_entrypoints:
        issues.append(f"{owner.record_type}: review-only owner exposes auto entrypoint")
    if not owner.business_fact_tables:
        issues.append(f"{owner.record_type}: missing business tables")
    return issues


def assemble_business_write_ownership(
    modules: Iterable[Mapping[str, Any]],
) -> BusinessWriteOwnership:
    """Copy only explicit module metadata; never load a customer or Registry."""

    ordered: list[tuple[bool, int, int, BusinessWriteOwner]] = []
    seen: set[str] = set()
    required = {
        "domain", "auto_write_enabled", "allowed_auto_entrypoints",
        "allowed_review_entrypoint", "business_fact_tables",
    }
    for module in modules:
        if not isinstance(module, Mapping):
            raise BusinessWriteOwnershipRegistryError("invalid module description")
        ownership = module.get("ownership", {})
        if not isinstance(ownership, Mapping):
            raise BusinessWriteOwnershipRegistryError("invalid module ownership")
        rows = ownership.get("record_types", [])
        if not isinstance(rows, (list, tuple)):
            raise BusinessWriteOwnershipRegistryError("invalid record_type descriptions")
        for row in rows:
            if not isinstance(row, Mapping):
                raise BusinessWriteOwnershipRegistryError("invalid record_type description")
            record_type = row.get("record_type")
            if not isinstance(record_type, str) or not record_type.strip():
                raise BusinessWriteOwnershipRegistryError("missing record_type")
            record_type = record_type.strip()
            if record_type in seen:
                raise BusinessWriteOwnershipRegistryError(f"duplicate record_type: {record_type}")
            seen.add(record_type)
            if "business_write" not in row:
                continue
            metadata = row["business_write"]
            if not isinstance(metadata, Mapping) or required - metadata.keys() or metadata.keys() - (required | {"notes", "order"}):
                raise BusinessWriteOwnershipRegistryError(f"{record_type}: invalid business_write fields")
            writer = row.get("canonical_writer")
            text_fields = (writer, metadata["domain"], metadata["allowed_review_entrypoint"])
            if any(not isinstance(value, str) or not value.strip() for value in text_fields):
                raise BusinessWriteOwnershipRegistryError(f"{record_type}: missing canonical_writer/domain/review entrypoint")
            if type(metadata["auto_write_enabled"]) is not bool or not isinstance(metadata.get("notes", ""), str):
                raise BusinessWriteOwnershipRegistryError(f"{record_type}: invalid auto flag/notes")
            for field in ("allowed_auto_entrypoints", "business_fact_tables"):
                values = metadata[field]
                if not isinstance(values, (list, tuple)) or any(not isinstance(value, str) or not value.strip() for value in values) or len(values) != len(set(values)):
                    raise BusinessWriteOwnershipRegistryError(f"{record_type}: invalid {field}")
            order = metadata.get("order")
            if "order" in metadata and (type(order) is not int or order < 0):
                raise BusinessWriteOwnershipRegistryError(f"{record_type}: invalid display order")
            owner = BusinessWriteOwner(
                record_type=record_type, domain=metadata["domain"],
                canonical_writer=writer, auto_write_enabled=metadata["auto_write_enabled"],
                allowed_auto_entrypoints=tuple(metadata["allowed_auto_entrypoints"]),
                allowed_review_entrypoint=metadata["allowed_review_entrypoint"],
                business_fact_tables=tuple(metadata["business_fact_tables"]),
                notes=metadata.get("notes", ""),
            )
            issues = _owner_issues(owner)
            if issues:
                raise BusinessWriteOwnershipRegistryError("; ".join(issues))
            # ``order`` preserves directory display order only; it never schedules execution.
            ordinal = len(ordered)
            ordered.append((order is None, order if order is not None else ordinal, ordinal, owner))
    owners = tuple(row[3] for row in sorted(ordered, key=lambda row: row[:3]))
    return BusinessWriteOwnership(
        owners=owners,
        by_record_type=MappingProxyType({owner.record_type: owner for owner in owners}),
    )


def list_business_write_owners(*, catalog: BusinessWriteOwnership) -> list[dict[str, Any]]:
    return [owner.to_dict() for owner in catalog.owners]


def get_business_write_owner(record_type: str, *, catalog: BusinessWriteOwnership) -> BusinessWriteOwner | None:
    return catalog.by_record_type.get(str(record_type or "").strip())


def summarize_business_write_ownership(*, catalog: BusinessWriteOwnership) -> dict[str, Any]:
    domain_counts: dict[str, int] = {}
    for owner in catalog.owners:
        domain_counts[owner.domain] = domain_counts.get(owner.domain, 0) + 1
    return {
        "schema_version": BUSINESS_WRITE_OWNERSHIP_SCHEMA_VERSION,
        "record_type_count": len(catalog.owners),
        "domain_counts": domain_counts,
        "business_fact_write_enabled": bool(catalog.owners),
        "business_fact_auto_write_enabled": any(owner.auto_write_enabled for owner in catalog.owners),
        "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
        "new_mcp_business_write_enabled": False,
        "mcp_direct_sql_writer_enabled": False,
        "policy": "Business facts may be auto-written only by existing backend apply/gate owners; MCP/SDK only delegate to those owners.",
    }


def validate_business_write_ownership(*, catalog: BusinessWriteOwnership) -> list[str]:
    issues: list[str] = []
    seen: set[str] = set()
    for owner in catalog.owners:
        if owner.record_type in seen:
            issues.append(f"duplicate record_type: {owner.record_type}")
        seen.add(owner.record_type)
        issues.extend(_owner_issues(owner))
    return issues
