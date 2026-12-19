"""Fail-closed gates for legacy MCL-4 writers and operator scripts.

This is a thin projection of the existing build-time Profile.  It does not
select a writer or add a second business authority; it only prevents a known
legacy entrypoint from running when its owning module is absent.

The module ids, their ``*_module_disabled`` codes and the record_type they own
are read from the formal Runtime module manifests, the same declared source
``backend/kernel/runtime/business_write_ownership_service.py`` reads for
``canonical_writer``.  Nothing here keeps a second hand-written copy of an
ownership fact.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from functools import lru_cache
from pathlib import Path
from types import MappingProxyType
from typing import Any

from backend.architecture.enterprise_operations_public import require_module_enabled


class CoreBusinessOwnershipRegistryError(RuntimeError):
    """Fail-closed: a record_type did not resolve to exactly one owning module."""


@lru_cache(maxsize=1)
def _formal_manifests(root: Path) -> tuple[Mapping[str, object], ...]:
    from backend.architecture.platform_native_manifest import (
        load_formal_runtime_manifests,
    )
    from backend.architecture.runtime_startup import declared_profile_id

    return tuple(
        manifest
        for manifest in load_formal_runtime_manifests(root=root, profile_id=declared_profile_id())
        if isinstance(manifest, dict)
    )


def _module_id(manifest: Mapping[str, object]) -> str:
    return str(manifest.get("module_id") or "").strip()


@lru_cache(maxsize=1)
def _module_disabled_codes(root: Path) -> Mapping[str, str]:
    """``module_id -> activation.disabled_error_code`` from the manifests."""

    codes: dict[str, str] = {}
    for manifest in _formal_manifests(root):
        activation = manifest.get("activation") or {}
        code = str(activation.get("disabled_error_code") or "").strip()
        module_id = _module_id(manifest)
        if module_id and code:
            codes[module_id] = code
    return MappingProxyType(codes)


@lru_cache(maxsize=1)
def _trade_record_modules(root: Path) -> Mapping[str, str]:
    """``record_type -> owning module_id`` from ``ownership.record_types``."""

    candidates: dict[str, list[str]] = {}
    for manifest in _formal_manifests(root):
        module_id = _module_id(manifest)
        ownership = manifest.get("ownership") or {}
        for row in ownership.get("record_types") or []:
            if not isinstance(row, dict):
                continue
            record_type = str(row.get("record_type") or "").strip()
            if not record_type or not module_id:
                continue
            owners = candidates.setdefault(record_type, [])
            if module_id not in owners:
                owners.append(module_id)
    resolved: dict[str, str] = {}
    for record_type, owners in candidates.items():
        if len(owners) != 1:
            raise CoreBusinessOwnershipRegistryError(
                f"{record_type}: manifests declare {len(owners)} owning "
                "module(s) (expected exactly 1)"
            )
        resolved[record_type] = owners[0]
    return MappingProxyType(resolved)


def module_disabled_codes(*, root: Path) -> Mapping[str, str]:
    return _module_disabled_codes(Path(root).resolve())


def trade_record_modules(*, root: Path) -> Mapping[str, str]:
    return _trade_record_modules(Path(root).resolve())


def require_manifest_module_enabled(module_id: str, *, registry: Any) -> None:
    """Reject with the module's own declared disabled code when it is absent."""

    error_code = module_disabled_codes(root=registry.repo_root).get(module_id)
    if error_code is None:
        raise ValueError(f"unsupported_core_business_module:{module_id}")
    require_module_enabled(module_id, error_code, registry=registry)


def require_core_business_modules(module_ids: Iterable[str], *, registry: Any) -> None:
    for module_id in sorted(set(module_ids)):
        require_manifest_module_enabled(module_id, registry=registry)


def require_trade_record_module_enabled(record_type: str, *, registry: Any) -> None:
    module_id = trade_record_modules(root=registry.repo_root).get(str(record_type or "").strip())
    if module_id is not None:
        require_manifest_module_enabled(module_id, registry=registry)


__all__ = [
    "CoreBusinessOwnershipRegistryError",
    "module_disabled_codes",
    "require_core_business_modules",
    "require_manifest_module_enabled",
    "require_trade_record_module_enabled",
    "trade_record_modules",
]
