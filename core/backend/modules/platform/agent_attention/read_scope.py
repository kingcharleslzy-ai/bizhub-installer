"""Which modules the current Host caller may read: one scope for work items and company activity.

The Profile registers ``read_module_permissions`` (module -> existing domain read
grant) once through its attention policy; grants come from Host claims, never
from model-supplied parameters. Without a registered table only trusted
internal callers (no web actor) read anything.
"""
from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from inspect import isasyncgenfunction, isawaitable, isgeneratorfunction

from fastapi import Depends, Request
from fastapi.concurrency import contextmanager_in_threadpool
from sqlalchemy.ext.asyncio import AsyncSession

from backend.routers.auth import current_authenticated_actor, current_management_permissions


async def _get_injected_read_session(request: Request):
    """Native providers need no session. Honour the host's injected database when supplied."""
    from backend.database import get_db

    override = request.app.dependency_overrides.get(get_db)
    if override is None:
        yield None
    elif isasyncgenfunction(override):
        async with asynccontextmanager(override)() as session:
            yield session
    elif isgeneratorfunction(override):
        async with contextmanager_in_threadpool(contextmanager(override)()) as session:
            yield session
    else:
        session = override()
        yield await session if isawaitable(session) else session


def uses_local_business_history() -> bool:
    return False


def business_history_session() -> AsyncSession:
    """Native ERPNext providers need no local SQLite engine."""
    return AsyncSession()


async def get_business_history_session(injected: AsyncSession | None = Depends(_get_injected_read_session)):
    if injected is not None:
        yield injected
        return
    async with business_history_session() as session:
        yield session


def runtime_modules() -> frozenset[str]:
    from backend.architecture.profile_registry import get_runtime_registry

    return frozenset(item["module_id"] for item in get_runtime_registry().payload.get("modules", []))


def _permissions() -> dict[str, str]:
    from .attention_policy import attention_policy

    return dict(attention_policy().read_module_permissions or {})


def allowed_read_modules() -> frozenset[str] | None:
    """Reuse Host claims for HTTP and Agent calls; no model-supplied grants.

    Calls outside a web Host use the existing authenticated operator/internal
    runtime boundary. HTTP requests always have an authenticated actor.
    """
    if current_authenticated_actor() is None:
        return None
    granted = current_management_permissions()
    return _with_runtime_modules({module for module, permission in _permissions().items() if permission in granted})


def full_read_modules() -> frozenset[str]:
    """The scope of a Host holding every grant; background snapshots read with it."""
    return _with_runtime_modules(set(_permissions()))


def _with_runtime_modules(allowed: set[str]) -> frozenset[str]:
    allowed.update(module for module in runtime_modules() if module.rsplit(".", 1)[-1] in allowed)
    return frozenset(allowed)
