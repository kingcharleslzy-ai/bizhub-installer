"""BizHub BOS 后端 — FastAPI 应用入口.

BizHub backend API application: kernel runtime assembly, formal module
routers and Registry-driven background jobs.
"""

import asyncio
import contextlib
import logging

from contextlib import asynccontextmanager
from pathlib import Path
from fastapi import Depends, FastAPI
from fastapi.middleware.cors import CORSMiddleware
from fastapi.middleware.gzip import GZipMiddleware
from fastapi.responses import JSONResponse, PlainTextResponse

from .architecture.profile_registry import RuntimeRegistryError, get_runtime_registry
from .architecture.runtime_startup import declare_runtime_from_settings
from .config import settings
from .routers.auth import (
    MANAGEMENT_ROUTER_POLICIES,
    ManagementRoutePolicy,
    require_management_route_access,
)
from .runtime_lifecycle import dispose_live_database, ensure_live_database_ready, run_profile_startup_hooks, stop_live_background_tasks

logging.basicConfig(level=logging.INFO, format="%(asctime)s %(name)s %(levelname)s %(message)s")
logger = logging.getLogger(__name__)

DEPLOY_MAINTENANCE_EXEMPT_PATHS = frozenset({"/health", "/api/health"})


def management_router_policy(policy_key: str) -> ManagementRoutePolicy:
    return MANAGEMENT_ROUTER_POLICIES[policy_key]


def management_router_dependencies(policy_key: str) -> list[object]:
    return [Depends(require_management_route_access(management_router_policy(policy_key)))]


def deploy_maintenance_guard_active(path: str) -> bool:
    """Fail closed on live HTTP traffic while deploy may roll SQLite back."""

    return (
        settings.app_mode == "live"
        and path not in DEPLOY_MAINTENANCE_EXEMPT_PATHS
        and Path(settings.deploy_maintenance_lock_path).is_file()
    )


def start_live_background_tasks() -> dict[str, asyncio.Task]:
    registry = get_runtime_registry()
    tasks: dict[str, asyncio.Task] = {}
    for binding in registry.job_bindings("api"):
        tasks[binding["job_id"]] = asyncio.create_task(registry.resolve_symbol(binding["factory"])())
        logger.info(
            "Background job %s started, module=%s, target=%s",
            binding["job_id"],
            binding.get("module_id"),
            binding.get("runtime_target"),
        )
    return tasks


def register_profile_routers(app: FastAPI, *, mode: str) -> None:
    registry = get_runtime_registry()
    for binding in registry.router_bindings(mode):
        router = registry.resolve_symbol(f"{binding['module']}:{binding['symbol']}")
        dependency = binding["dependency"]
        if dependency == "none":
            dependencies: list[object] = []
        elif str(dependency).startswith("management:"):
            dependencies = management_router_dependencies(str(dependency).split(":", 1)[1])
        else:
            raise RuntimeRegistryError(
                "router_dependency_invalid",
                f"unsupported dependency binding {dependency!r}",
            )
        app.include_router(router, dependencies=dependencies)


@asynccontextmanager
async def lifespan(app: FastAPI):
    background_tasks: dict[str, asyncio.Task] = {}
    startup_hook_tasks: set[asyncio.Task] = set()

    try:
        await ensure_live_database_ready()
        tasks_before_hooks = asyncio.all_tasks()
        try:
            run_profile_startup_hooks(background_tasks)
        finally:
            # Synchronous hooks schedule warmups on this running loop.
            startup_hook_tasks = asyncio.all_tasks() - tasks_before_hooks - set(background_tasks.values())
        if settings.run_background_loops:
            background_tasks.update(start_live_background_tasks())
        else:
            logger.info("Background loops disabled for this API process")

        yield
    finally:
        try:
            if background_tasks:
                await stop_live_background_tasks(background_tasks)
        finally:
            try:
                if startup_hook_tasks:
                    _, pending = await asyncio.wait(
                        startup_hook_tasks,
                        timeout=settings.startup_hook_shutdown_timeout_seconds,
                    )
                    for task in pending:
                        task.cancel()
                    # Retrieve failures and await cancellation cleanup before disposal.
                    await asyncio.gather(*startup_hook_tasks, return_exceptions=True)
            finally:
                await dispose_live_database()


_ROUTE_EFFECTS: list[tuple[str, object, int, str]] | None = None


def _registered_read_request(scope: dict) -> bool:
    """这次请求打到的接口在接口登记里是不是只读；登记里没有的接口，查看类方法（GET/HEAD）算只读。"""

    global _ROUTE_EFFECTS
    method, path = str(scope.get("method") or ""), str(scope.get("path") or "")
    if _ROUTE_EFFECTS is None:
        from starlette.routing import compile_path

        try:
            rows = [row for row in get_runtime_registry().route_catalog() if row.get("surface_id") == "management_api"]
        except RuntimeRegistryError:
            rows = []
        # 写死的路径排在带参数的前面（/api/crystals/manifest 先于 /api/crystals/{crystal_ref}）
        _ROUTE_EFFECTS = sorted(
            ((str(row["method"]), compile_path(str(row["path"]))[0], str(row["path"]).count("{"), str(row.get("effect") or ""))
             for row in rows),
            key=lambda item: item[2],
        )
    for route_method, pattern, _params, effect in _ROUTE_EFFECTS:
        if route_method == method and pattern.match(path):
            return effect == "read"
    return method in {"GET", "HEAD"}


def create_app() -> FastAPI:
    declare_runtime_from_settings()
    app = FastAPI(
        title=settings.app_title,
        description=settings.app_description,
        version="0.2.0",
        lifespan=lifespan,
    )

    app.add_middleware(
        CORSMiddleware,
        allow_origins=settings.cors_allowed_origin_list,
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
        expose_headers=["X-Bizhub-Computed-At"],
    )
    app.add_middleware(GZipMiddleware, minimum_size=1024)

    from backend.kernel.runtime.public import SnapshotPreparing

    @app.exception_handler(SnapshotPreparing)
    async def snapshot_preparing(_request, exc: SnapshotPreparing):
        # 冷快照还没算出来：一律回“××正在算，算好自动换上”，正文不带数据，页面下一轮再取（全站只这一处）。
        return JSONResponse(status_code=202, content={"status": "preparing", "message": str(exc)},
                            headers={"Cache-Control": "no-store"})

    @app.exception_handler(Exception)
    async def unhandled_program_error(request, exc: Exception):
        # 接口里没接住的程序错误：照旧回 500，同时报成“程序报错”异常进值班台。
        from backend.modules.platform.operations.public import is_program_error, report_program_error

        if is_program_error(exc) and settings.erpnext_base_url:
            route = getattr(request.scope.get("route"), "path", None) or request.url.path
            # 同一个错 10 分钟只真写一次，其余立刻返回；写的那次最多等 5 秒。
            with contextlib.suppress(Exception):
                await asyncio.wait_for(report_program_error(f"接口 {request.method} {route}", exc), timeout=5)
        return PlainTextResponse("Internal Server Error", status_code=500)

    @app.middleware("http")
    async def read_request_cache_scope(request, call_next):
        # 只读请求整个请求共用一份读缓存（各模块对外部账本的逐个读在这里批量取一次）。
        # 只读按接口登记的读写标记认（如卡片详情是 POST 但登记为只读），不按请求方法猜。
        if not _registered_read_request(request.scope):
            return await call_next(request)
        from backend.kernel.runtime.public import read_request_cache, read_request_scope
        async with read_request_scope():
            response = await call_next(request)
            # 这次用到的算出结果里最早那份算于何时（统一口径，页面显示“算于几点几分”）
            computed_at = (read_request_cache() or {}).get("computed_at")
            if computed_at:
                response.headers["X-Bizhub-Computed-At"] = computed_at
            return response

    @app.middleware("http")
    async def deploy_maintenance_guard(request, call_next):
        if deploy_maintenance_guard_active(request.url.path):
            return JSONResponse(
                status_code=503,
                content={"detail": "deployment maintenance in progress"},
                headers={"Retry-After": "5", "Cache-Control": "no-store"},
            )
        return await call_next(request)

    register_profile_routers(app, mode="live")

    return app


app = create_app()
