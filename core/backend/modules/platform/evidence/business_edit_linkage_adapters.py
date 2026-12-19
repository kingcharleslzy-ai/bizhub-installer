"""Platform shell for dataset-specific linkage adapters of audited business edits.

Each customer module contributes its own adapters through the
``business.edit_linkage.<module_id>`` capability; the platform shell only
assembles and dispatches.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from typing import Any, Mapping

from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.schemas.source_trace import BusinessEditImpactOut


@dataclass(slots=True)
class BusinessEditLinkageContext:
    db: AsyncSession
    dataset_key: str
    row_id: int
    original: dict[str, Any]
    patch: dict[str, Any]


def _impact(level: str, code: str, message: str) -> BusinessEditImpactOut:
    return BusinessEditImpactOut(level=level, code=code, message=message)


def _jsonable(value: Any) -> Any:
    if hasattr(value, "isoformat"):
        return value.isoformat()
    if isinstance(value, Decimal):
        return str(value)
    if isinstance(value, list):
        return [_jsonable(item) for item in value]
    if isinstance(value, dict):
        return {str(key): _jsonable(item) for key, item in value.items()}
    return value


def _loads_json(value: str | None, default: Any) -> Any:
    if not value:
        return default
    try:
        return json.loads(value)
    except json.JSONDecodeError:
        return default


def _dump_json(value: Any) -> str:
    return json.dumps(_jsonable(value), ensure_ascii=False, sort_keys=True)


def _values_equal(left: Any, right: Any) -> bool:
    if left in (None, "") and right in (None, ""):
        return True
    if isinstance(left, Decimal) or isinstance(right, Decimal):
        try:
            return Decimal(str(left)) == Decimal(str(right))
        except (InvalidOperation, TypeError, ValueError):
            return False
    return str(left) == str(right)


def _to_int_or_none(value: Any) -> int | None:
    if value in (None, ""):
        return None
    try:
        return int(Decimal(str(value)))
    except (InvalidOperation, ValueError, TypeError):
        return None


class BusinessEditLinkageAdapter:
    """Base adapter. New datasets should subclass this instead of editing the core service."""

    def preview_impacts(self, context: BusinessEditLinkageContext) -> list[BusinessEditImpactOut]:
        _ = context
        return []

    async def validate(self, context: BusinessEditLinkageContext) -> list[BusinessEditImpactOut]:
        _ = context
        return []


@dataclass(frozen=True)
class EditLinkageContribution:
    module_id: str
    adapters: Mapping[str, BusinessEditLinkageAdapter]


def assemble_edit_linkage_adapters(registry: Any) -> dict[str, BusinessEditLinkageAdapter]:
    """Resolve edit-linkage providers through this Registry, rejecting duplicates."""
    adapters: dict[str, BusinessEditLinkageAdapter] = {}
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"business.edit_linkage.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(capability, "edit_linkage_adapters")()
        if not isinstance(contribution, EditLinkageContribution) or contribution.module_id != module_id:
            raise ValueError(f"edit_linkage_provider_mismatch:{module_id}")
        for dataset_key, adapter in contribution.adapters.items():
            if dataset_key in adapters:
                raise ValueError(f"edit_linkage_duplicate:{dataset_key}")
            adapters[dataset_key] = adapter
    return adapters


_EDIT_LINKAGE_ADAPTERS: dict[str, BusinessEditLinkageAdapter] | None = None


def edit_linkage_adapters() -> dict[str, BusinessEditLinkageAdapter]:
    global _EDIT_LINKAGE_ADAPTERS
    if _EDIT_LINKAGE_ADAPTERS is None:
        _EDIT_LINKAGE_ADAPTERS = assemble_edit_linkage_adapters(get_runtime_registry())
    return _EDIT_LINKAGE_ADAPTERS


def reset_edit_linkage_adapters_cache() -> None:
    global _EDIT_LINKAGE_ADAPTERS
    _EDIT_LINKAGE_ADAPTERS = None


def get_business_edit_linkage_adapter(dataset_key: str) -> BusinessEditLinkageAdapter:
    return edit_linkage_adapters().get(dataset_key, BusinessEditLinkageAdapter())
