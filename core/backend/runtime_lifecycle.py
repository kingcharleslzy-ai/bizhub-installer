"""Runtime lifecycle primitives shared by the web and worker processes."""

from __future__ import annotations

import asyncio
import contextlib
import logging

from .architecture.profile_registry import get_runtime_registry


logger = logging.getLogger(__name__)


async def ensure_live_database_ready() -> None:
    """Legacy business SQLite is retired; live runtime reads and writes ERPNext directly."""
    return None


async def dispose_live_database() -> None:
    """No local business SQLite engine is held open in ERPNext-native runtime."""
    return None


def run_profile_startup_hooks(background_tasks: dict[str, asyncio.Task]) -> None:
    registry = get_runtime_registry()
    for binding in registry.startup_hook_bindings():
        hook = registry.resolve_symbol(binding["factory"])
        task = hook()
        if isinstance(task, asyncio.Task):
            background_tasks[binding["hook_id"]] = task


async def stop_live_background_tasks(tasks: dict[str, asyncio.Task]) -> None:
    for task in tasks.values():
        task.cancel()
    for task in tasks.values():
        with contextlib.suppress(asyncio.CancelledError):
            await task
