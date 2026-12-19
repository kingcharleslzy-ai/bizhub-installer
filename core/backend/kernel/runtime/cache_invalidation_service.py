from __future__ import annotations

import logging
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from pathlib import Path
from threading import Lock
from time import monotonic
from typing import Any
from uuid import uuid4
from weakref import WeakKeyDictionary

from sqlalchemy.orm import Session

from .runtime_path_service import repository_root


_logger = logging.getLogger(__name__)
_BUSINESS_READ_CACHE_CLEARERS: dict[str, Callable[[], None]] = {}
_PUBLISHED_SNAPSHOT_REFRESHERS: dict[str, Callable[[Any], Awaitable[None]]] = {}
_PUBLISHED_EXTERNAL_REVISIONS: dict[str, Callable[[], Any]] = {}
_EXTERNAL_SNAPSHOT_VERSIONS: dict[tuple[str, str], Any] = {}
_PUBLISHED_SNAPSHOT_VERSIONS: dict[str, tuple[Any, ...]] = {}
_MEMORY_POOL_SCOPES: WeakKeyDictionary[Any, str] = WeakKeyDictionary()
_MEMORY_POOL_SCOPES_LOCK = Lock()


def register_business_read_cache(name: str, clearer: Callable[[], None]) -> None:
    """Register a process-local read cache without reversing into its owner."""

    normalized_name = str(name or "").strip()
    if not normalized_name:
        raise ValueError("business read cache name is required")
    if not callable(clearer):
        raise TypeError("business read cache clearer must be callable")
    _BUSINESS_READ_CACHE_CLEARERS[normalized_name] = clearer


def registered_business_read_cache_names() -> tuple[str, ...]:
    """Return the deterministic registry surface for guardrails and diagnostics."""

    return tuple(sorted(_BUSINESS_READ_CACHE_CLEARERS))


def business_data_cache_scope(db: Any | None = None) -> str:
    """Return a stable process-local identity for a database binding."""

    if db is None:
        return "no-bind"

    bind = getattr(db, "bind", None)
    if bind is None:
        return "no-bind"

    engine = getattr(bind, "engine", bind)
    url = getattr(bind, "url", None) or getattr(engine, "url", None)
    if url is not None:
        if (
            getattr(url, "get_backend_name", lambda: None)() == "sqlite"
            and getattr(url, "database", None) in (None, "", ":memory:")
        ):
            # Anonymous SQLite databases belong to their pool, not their URL.
            # A token cannot alias a disposed/collected pool through id reuse.
            pool = engine.pool
            with _MEMORY_POOL_SCOPES_LOCK:
                token = _MEMORY_POOL_SCOPES.get(pool)
                if token is None:
                    token = f"sqlite-memory-pool:{uuid4().hex}"
                    _MEMORY_POOL_SCOPES[pool] = token
                return token
        return str(url)

    return f"bind:{id(bind)}"


def _sqlite_path_from_url(database_url: str) -> Path | None:
    raw = str(database_url or "").split("?", 1)[0]
    for prefix in ("sqlite+aiosqlite:///", "sqlite+pysqlite:///", "sqlite:///"):
        if not raw.startswith(prefix):
            continue
        path_text = raw[len(prefix) :]
        if not path_text or path_text == ":memory:":
            return None
        path = Path(path_text).expanduser()
        if not path.is_absolute():
            path = repository_root() / path
        return path.resolve()
    return None


def business_data_cache_version(db: Any | None = None) -> tuple[int, int, int, int]:
    """Return a cheap cross-process SQLite change marker (database + WAL)."""

    path = _sqlite_path_from_url(business_data_cache_scope(db))
    if path is None:
        return (0, 0, 0, 0)

    def stat_marker(candidate: Path, *, ignore_empty: bool = False) -> tuple[int, int]:
        try:
            stat = candidate.stat()
        except OSError:
            return (0, 0)
        if ignore_empty and stat.st_size == 0:
            return (0, 0)
        return (int(stat.st_mtime_ns), int(stat.st_size))

    return (*stat_marker(path), *stat_marker(Path(f"{path}-wal"), ignore_empty=True))


def invalidate_business_read_caches() -> None:
    """Clear process-local read caches after a committed business write."""

    for name in registered_business_read_cache_names():
        _BUSINESS_READ_CACHE_CLEARERS[name]()


class PublishedSnapshotRefreshError(RuntimeError):
    """A committed-revision rebuild failed: the entry must not resolve with a known-stale snapshot."""


def register_published_snapshot_refresher(name: str, refresh: Callable[[Any], Awaitable[None]],
                                          *, external_revision: Callable[[], Any] | None = None) -> None:
    """Register a module's committed-view snapshot rebuild (its startup warmup) without reversing into it."""

    normalized_name = str(name or "").strip()
    if not normalized_name or not callable(refresh):
        raise ValueError("published snapshot refresher needs a name and an async callable")
    _PUBLISHED_SNAPSHOT_REFRESHERS[normalized_name] = refresh
    if external_revision is not None:
        _PUBLISHED_EXTERNAL_REVISIONS[normalized_name] = external_revision
    else:
        _PUBLISHED_EXTERNAL_REVISIONS.pop(normalized_name, None)


async def refresh_published_snapshots(db: Any | None = None) -> None:
    """Rebuild published snapshots when the committed revision moved.

    Business sessions run it automatically at every new transaction (see
    :class:`CommittedRevisionSession`); entries never call it by hand.

    The revision advances in the same transaction as any business write (and
    rolls back with it), so a retired name relation reaches every process at
    its next entry. Refreshers read fresh sessions on the entry's own database
    (``db``'s engine; the process default without one): rows the caller has not
    committed are never published to other requests.
    """

    if not _PUBLISHED_SNAPSHOT_REFRESHERS:
        return
    scope = business_data_cache_scope(db)
    for name, marker in _PUBLISHED_EXTERNAL_REVISIONS.items():
        key, version = (scope, name), marker()
        if key in _EXTERNAL_SNAPSHOT_VERSIONS and _EXTERNAL_SNAPSHOT_VERSIONS[key] == version:
            continue
        if await _PUBLISHED_SNAPSHOT_REFRESHERS[name](None) is False:
            raise PublishedSnapshotRefreshError("external_snapshot_refresh_failed")
        _EXTERNAL_SNAPSHOT_VERSIONS[key] = version

    names = tuple(sorted(_PUBLISHED_SNAPSHOT_REFRESHERS.keys() - _PUBLISHED_EXTERNAL_REVISIONS.keys()))
    if not names:
        return
    await _refresh_native_snapshots(scope, names)


# 老库关了就没有“业务修订号”：直读 ERPNext 的词表（规格叫法、单位、质量叫法等）改按时间刷新——
# 离上次刷新成功超过这个间隔、或本进程刚写过主档（mark_published_snapshots_stale），下一个业务入口重读一遍；
# 读失败不记成功，过一小会儿下一个入口再试，不再像以前那样只在进程启动时读一次、失败就一直空着（12-05）。
NATIVE_SNAPSHOT_REFRESH_SECONDS = 300
NATIVE_SNAPSHOT_RETRY_SECONDS = 30
_NATIVE_SNAPSHOT_REFRESHED_AT: dict[str, float] = {}
_NATIVE_SNAPSHOT_FAILED_AT: dict[str, float] = {}


def mark_published_snapshots_stale() -> None:
    """本进程刚改了主档（叫法、规格、单位等）：下一个业务入口重读词表，不等刷新间隔。"""

    _NATIVE_SNAPSHOT_REFRESHED_AT.clear()
    _NATIVE_SNAPSHOT_FAILED_AT.clear()


async def _refresh_native_snapshots(scope: str, names: tuple[str, ...]) -> None:
    now = monotonic()
    refreshed, failed = _NATIVE_SNAPSHOT_REFRESHED_AT.get(scope), _NATIVE_SNAPSHOT_FAILED_AT.get(scope)
    if refreshed is not None and now - refreshed < NATIVE_SNAPSHOT_REFRESH_SECONDS:
        return
    if failed is not None and now - failed < NATIVE_SNAPSHOT_RETRY_SECONDS:
        return
    results = [await _PUBLISHED_SNAPSHOT_REFRESHERS[name](None) for name in names]
    if any(result is False for result in results):
        # 不拦业务入口（各词表读失败时保留上一份），只是不记成功，稍后再试。
        _NATIVE_SNAPSHOT_FAILED_AT[scope] = monotonic()
        _logger.warning(
            "native published snapshot refresh failed: %s",
            [name for name, result in zip(names, results) if result is False],
        )
        return
    _NATIVE_SNAPSHOT_FAILED_AT.pop(scope, None)
    _NATIVE_SNAPSHOT_REFRESHED_AT[scope] = monotonic()


class CommittedRevisionSession(Session):
    """Sync session class behind business ``AsyncSession`` factories."""


def live_connection_info(conn: Any) -> dict[str, Any] | None:
    # 读取已失效连接的 info 会触发重连，回滚途中会报错。
    if getattr(conn, "invalidated", False) or getattr(conn, "closed", False):
        return None
    return conn.info
