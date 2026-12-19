"""Bind a Profile by name to its committed Lock and generated Registry."""

from __future__ import annotations

import re

from backend.kernel.profile_registry import (
    RegistryFiles,
    RuntimeRegistry as KernelRuntimeRegistry,
    RuntimeRegistryError,
    registered_business_facts,
    validate_module_graph,
)


_PROFILE_ID = re.compile(r"[a-z0-9]+(?:-[a-z0-9]+)*")


def registry_files(profile_id: str | None) -> RegistryFiles:
    """Profile ``<id>`` is ``backend/profiles/<id>.lock.json`` plus its generated Registry."""
    if not isinstance(profile_id, str) or not _PROFILE_ID.fullmatch(profile_id):
        raise RuntimeRegistryError("runtime_profile_invalid", f"unsupported runtime Profile {profile_id!r}")
    return RegistryFiles(
        profile_id=profile_id,
        registry=f"backend/generated/{profile_id.replace('-', '_')}_runtime_registry.v1.json",
        profile_lock=f"backend/profiles/{profile_id}.lock.json",
    )


class RuntimeRegistry(KernelRuntimeRegistry):
    """Architecture Registry adapter; loading requires explicit file bindings."""


def get_runtime_registry() -> RuntimeRegistry:
    """Read the entrypoint's declared Registry; never select a customer here."""
    from .runtime_startup import _get_declared_registry

    return _get_declared_registry()
