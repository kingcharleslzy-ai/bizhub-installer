"""Live background worker entrypoint.

Runs collector + agent consumer loops outside the web API process so the
small-PC live backend is not a single fragile uvicorn process. One process may
host several roles; each loop keeps its own supervised restart.
"""

from __future__ import annotations

import asyncio
import argparse
import contextlib
import logging
import os
import signal
from collections.abc import Awaitable, Callable, Iterable
from concurrent.futures import ThreadPoolExecutor

from .architecture.runtime_startup import declare_runtime_from_settings, initialize_runtime
from .config import settings
from .runtime_lifecycle import dispose_live_database, ensure_live_database_ready, run_profile_startup_hooks, stop_live_background_tasks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

WorkerLoopFactory = Callable[[], Awaitable[None]]
WORKER_RESTART_DELAY_SECONDS = 5
_runtime_registry = declare_runtime_from_settings(install_host=False)
WORKER_ROLES = tuple(binding["job_id"] for binding in _runtime_registry.job_bindings("worker"))


def install_shutdown_signal_handlers(
    loop: asyncio.AbstractEventLoop,
    callback: Callable[[], None],
) -> list[signal.Signals]:
    registered: list[signal.Signals] = []
    for shutdown_signal in (signal.SIGTERM, signal.SIGINT):
        try:
            loop.add_signal_handler(shutdown_signal, callback)
        except (NotImplementedError, RuntimeError):
            continue
        registered.append(shutdown_signal)
    return registered


async def drain_source_executions() -> None:
    """不再领新批，等手上正在读的批读完；超过服务的停止时限由 systemd 结束进程。"""
    from .modules.platform.agent_runtime.source_lifecycle import active_source_executions, request_source_drain

    request_source_drain()
    while active_source_executions():
        await asyncio.sleep(1)


def build_worker_loop_factories(
    roles: Iterable[str] | None = None,
) -> dict[str, WorkerLoopFactory]:
    """Resolve worker loop factories, importing only the requested roles' modules.

    `roles=None` resolves every worker binding (used for `--role all` and by
    callers that need the full set). Passing a specific role subset keeps a
    single-role worker process from importing every other role's module.
    """
    bindings = _runtime_registry.job_bindings("worker")
    if roles is not None:
        role_set = set(roles)
        bindings = [binding for binding in bindings if binding["job_id"] in role_set]
    factories = {}
    for binding in bindings:
        factory = _runtime_registry.resolve_symbol(binding["factory"])
        factories[binding["job_id"]] = factory
    return factories


async def run_supervised_loop(
    name: str,
    loop_factory: WorkerLoopFactory,
    *,
    restart_delay_seconds: int = WORKER_RESTART_DELAY_SECONDS,
) -> None:
    restart_count = 0
    while True:
        try:
            logger.info("%s loop supervisor starting", name)
            await loop_factory()
            logger.warning(
                "%s loop exited unexpectedly without exception; restarting in %ds",
                name,
                restart_delay_seconds,
            )
        except asyncio.CancelledError:
            logger.info("%s loop supervisor cancelled", name)
            raise
        except Exception as exc:
            restart_count += 1
            logger.exception(
                "%s loop crashed (restart #%d), restarting in %ds: %s",
                name,
                restart_count,
                restart_delay_seconds,
                exc,
            )
            # 程序本身的错报成“程序报错”异常进值班台（同一个错 10 分钟只报一次）；报不出去不挡重启。
            from .modules.platform.operations.public import report_program_error

            with contextlib.suppress(Exception):
                await report_program_error(f"后台任务 {name}", exc)
        await asyncio.sleep(restart_delay_seconds)


def select_worker_loop_factories(
    role: str | None,
    *,
    factories: dict[str, WorkerLoopFactory] | None = None,
) -> dict[str, WorkerLoopFactory]:
    """Resolve one role, a comma-separated role list sharing one process, or 'all'."""
    selected_role = str(role or "all").strip().lower()
    if settings.generic_runtime and selected_role == "all":
        raise ValueError("请显式选择已配置的通用工种，默认不启动全部后台")
    if selected_role == "all":
        return factories if factories is not None else build_worker_loop_factories()
    selected_roles = tuple(dict.fromkeys(item.strip() for item in selected_role.split(",") if item.strip()))
    unsupported = [item for item in selected_roles if item not in WORKER_ROLES]
    if unsupported or not selected_roles:
        raise ValueError(
            f"unsupported worker role {selected_role!r}; expected one or more of "
            f"{', '.join(WORKER_ROLES)}"
        )
    if settings.generic_runtime:
        from .modules.platform.agent_runtime.public import validate_generic_worker
        for item in selected_roles:
            validate_generic_worker(item)
    # Resolve only the selected roles' bindings so a worker process does not
    # import every other role's module.
    available = factories if factories is not None else build_worker_loop_factories(roles=selected_roles)
    return {item: available[item] for item in selected_roles}


async def run_worker(*, role: str | None = None) -> None:
    declare_runtime_from_settings(install_host=False)

    await ensure_live_database_ready()
    initialize_runtime()
    # Worker roles write business tables too (collector, agent consumers), so
    # they run the same Profile startup hooks as the web lifespan — currently
    # the post-write attention dirty-mark engine hook installs in every worker
    # process regardless of its role.
    loop_factories = select_worker_loop_factories(role)
    if settings.generic_runtime:
        from filelock import FileLock

        # 通用工种支持单进程按需并存，按每个工种名分别持锁，防止不同容器重复消费同一工种。
        with contextlib.ExitStack() as stack:
            for role_name in sorted(loop_factories):
                stack.enter_context(FileLock(settings.deploy_path("data", f"{role_name}.lock"), timeout=0))
            if loop_factories.keys() & {"collector", "generic_reader", "channel_intake"}:
                from .modules.platform.source_ingress.public import message_store
                await message_store.verify_ingress_user()
            await _run_selected_workers(role, loop_factories)
    else:
        await _run_selected_workers(role, loop_factories)


async def _run_selected_workers(role: str | None, loop_factories: dict[str, WorkerLoopFactory]) -> None:
    loop = asyncio.get_running_loop()
    if len(loop_factories) > 1:
        # Each loop used to own a whole default pool in its own process; model
        # slot waits hold a pool thread, so a shared pool would let one loop's
        # waits starve the others' releases.
        loop.set_default_executor(
            ThreadPoolExecutor(max_workers=min(32, (os.cpu_count() or 1) + 4) * len(loop_factories))
        )
    startup_tasks: dict[str, asyncio.Task] = {}
    run_profile_startup_hooks(startup_tasks)
    tasks = {
        name: asyncio.create_task(run_supervised_loop(name, factory))
        for name, factory in loop_factories.items()
    }
    shutdown_requested = asyncio.Event()
    registered_signals = install_shutdown_signal_handlers(loop, shutdown_requested.set)

    workers_finished = asyncio.gather(*tasks.values())
    shutdown_waiter = asyncio.create_task(shutdown_requested.wait())
    logger.info(
        "Live background worker started role=%s supervised_loops=%s",
        role or "all",
        ",".join(tasks),
    )
    try:
        done, _ = await asyncio.wait(
            {workers_finished, shutdown_waiter},
            return_when=asyncio.FIRST_COMPLETED,
        )
        if workers_finished in done:
            await workers_finished
        else:
            logger.info("Live background worker shutdown requested; draining agent claims")
            await drain_source_executions()
    finally:
        shutdown_waiter.cancel()
        await stop_live_background_tasks({**tasks, **startup_tasks})
        if not workers_finished.done():
            workers_finished.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await workers_finished
        for shutdown_signal in registered_signals:
            loop.remove_signal_handler(shutdown_signal)
        await dispose_live_database()


def _parse_args(argv: list[str] | None = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Run one isolated BizHub worker role.")
    parser.add_argument(
        "--role",
        default="all",
        help=(
            f"Worker role ({', '.join(WORKER_ROLES)}), or a comma-separated list of roles "
            "that share one process. 'all' is retained only for the legacy monolithic unit."
        ),
    )
    return parser.parse_args(argv)


def main(argv: list[str] | None = None) -> None:
    args = _parse_args(argv)
    try:
        asyncio.run(run_worker(role=args.role))
    except KeyboardInterrupt:
        logger.info("Worker interrupted, exiting")


if __name__ == "__main__":
    main()
