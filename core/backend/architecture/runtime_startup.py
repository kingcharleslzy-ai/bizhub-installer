"""Explicit process Profile declaration and one-time Agent Host startup."""

from __future__ import annotations

from pathlib import Path
from threading import RLock

from .profile_registry import RuntimeRegistry, RuntimeRegistryError, registry_files


_REGISTRY: RuntimeRegistry | None = None
_INITIALIZING = False
_LOCK = RLock()


def _get_declared_registry() -> RuntimeRegistry:
    with _LOCK:
        if _REGISTRY is None:
            from backend.config import settings

            if settings.runtime_profile_id:
                return initialize_runtime(settings.runtime_profile_id, install_host=False)
            raise RuntimeRegistryError(
                "runtime_profile_not_declared",
                "设置 BIZHUB_RUNTIME_PROFILE_ID 或由入口显式声明 Profile 后再查询 Registry",
            )
        return _REGISTRY


def initialize_runtime(
    profile_id: str | None = None,
    *,
    repo_root: Path | None = None,
    install_host: bool = True,
) -> RuntimeRegistry:
    """Declare an explicit Profile, optionally installing its complete Host.

    No environment or customer default is inferred. Reentry uses the declared
    Registry and root; switching either requires a fresh process. A failed
    initial load or Host assembly never publishes a Registry.
    """
    global _REGISTRY, _INITIALIZING
    with _LOCK:
        if _INITIALIZING:
            raise RuntimeRegistryError(
                "runtime_initialization_in_progress", "recursive runtime startup is forbidden",
            )
        registry = _REGISTRY
        if registry is not None:
            if (
                profile_id is not None and profile_id != registry.payload["profile_id"]
            ) or (repo_root is not None and repo_root.resolve() != registry.repo_root):
                raise RuntimeRegistryError(
                    "runtime_profile_already_declared",
                    "this process serves one Profile and repository root; restart instead of switching",
                )
        elif profile_id is None:
            return _get_declared_registry()

        _INITIALIZING = True
        try:
            if registry is None:
                registry = RuntimeRegistry.load(repo_root, files=registry_files(profile_id))
            if install_host:
                from backend.modules.platform.agent_runtime.agent_host import initialize_agent_host

                initialize_agent_host(registry)
            _REGISTRY = registry
            return registry
        finally:
            _INITIALIZING = False


def declared_profile_id() -> str | None:
    """Return the process declaration, falling back to explicit configuration."""
    with _LOCK:
        if _REGISTRY is not None:
            return _REGISTRY.payload["profile_id"]
    from backend.config import settings

    return settings.runtime_profile_id or None


def declare_runtime_from_settings(
    *, repo_root: Path | None = None, install_host: bool = True,
) -> RuntimeRegistry:
    """Declare the configured Profile, or reuse an explicit process declaration."""
    from backend.config import settings

    return initialize_runtime(settings.runtime_profile_id or None, repo_root=repo_root, install_host=install_host)
