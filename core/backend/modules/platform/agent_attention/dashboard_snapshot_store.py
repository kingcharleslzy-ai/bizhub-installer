"""冷页面快照：存放、读取、多久算 stale，以及后台按时间重算。

快照是缓存，不是业务事实：大屏后台进程算好整份覆盖，网页进程读同一份，放进程共用缓存文件
（``kernel.runtime.shared_cache``，键 ``page_snapshot.<module_key>``），不存表；文件丢了或重启后，
网页请求不当场算，回“××正在算，算好自动换上”（``require_dashboard_snapshot_row``），后台下一轮补上。

重算按时间：每个快照算完隔 ``REFRESH_SECONDS``（重的隔 ``HEAVY_REFRESH_SECONDS``）再算（数据都在 ERPNext 了，老库写入信号不再代表数据变化）；
企业给了 ERPNext 变动标记时，标记没变就不算，最多隔 ``UNCHANGED_REFRESH_SECONDS`` 兜底一次；
重的（算一次一秒以上）合起来走内核共用节拍，最多占约三分之一的时间；本地日期一变全部重算（按日快照要翻日）。
第一次按清单顺序重建，读别的快照存量的排在被读者之后；此后最久未刷新的优先。

各企业只交出自己的快照清单 ``{module_key: compute(session) -> payload_json}``（按重建顺序），
由企业 worker 调 ``snapshot_refresh_loop(清单)`` 启动。
"""

from __future__ import annotations

import asyncio
import logging
import time
from collections.abc import Awaitable, Callable
from contextvars import ContextVar
from datetime import datetime, timezone
from types import SimpleNamespace
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.config import settings
from backend.kernel.runtime.public import (
    read_shared_cache,
    read_request_scope,
    release_free_heap,
    write_shared_cache,
)
from backend.timeutils import utc_now

logger = logging.getLogger(__name__)

# compute(session) -> 快照 JSON 文本。
ComputePayload = Callable[[Any], Awaitable[str]]

# 和以前每分钟收消息带动的重算节奏一样。
REFRESH_SECONDS = 60
# 企业给了 ERPNext 变动标记（跟官方单据通知，120 秒对账）时：标记没变就不重算，最多隔这么久兜底一次
# （标记没覆盖到的来源，比如本机状态文件，也不会一直不换）。没给标记或标记还没连上，照旧按 REFRESH_SECONDS。
UNCHANGED_REFRESH_SECONDS = 300
# 重的快照（上次算了 HEAVY_SECONDS 以上）标记变了也至少隔这么久再算。白天读单几秒就写一次待办或评论，标记一直在变，
# 消息摘要一次算约 36 秒，原来算完隔 60 秒又算，几乎不停地整读 ERPNext（12-06 回读：白天每小时 40～70 次，
# 是最大的后台常驻负担，#3693）。所有者 12-05 同意大屏可以晚一两分钟，所以重的按两分钟一份。
HEAVY_SECONDS = 10.0
HEAVY_REFRESH_SECONDS = 120
_KEY_PREFIX = "page_snapshot."
_FAILED_SNAPSHOTS: ContextVar[frozenset[str]] = ContextVar("dashboard_failed_snapshots", default=frozenset())


def _stored(key: str) -> SimpleNamespace | None:
    stored = read_shared_cache(key)
    if stored is None or not isinstance(stored[0], str):
        return None
    return SimpleNamespace(
        payload_json=stored[0],
        schema_version=1,
        generated_at=stored[1].astimezone(timezone.utc).replace(tzinfo=None),
    )


async def load_dashboard_snapshot_row(db: Any, module_key: str) -> SimpleNamespace | None:
    """按 module_key 读当下那份快照（``payload_json``、``generated_at`` 不带时区的 UTC）。

    没有（本企业没登记这个快照，或还没算出第一版）返回 None，调用方退回现算。
    同一轮里它依赖的快照刚算失败时报错，不拿旧的拼新的。``db`` 留着兼容老调用，不再用。
    """

    del db
    if module_key in _FAILED_SNAPSHOTS.get():
        raise RuntimeError(f"snapshot dependency failed: {module_key}")
    row = _stored(_KEY_PREFIX + module_key)
    if row is not None:
        row.module_key = module_key
    return row


async def require_dashboard_snapshot_row(db: Any, module_key: str, *, label: str) -> SimpleNamespace:
    """页面要的就是这份冷快照：有就给；还没算出来就报“正在算”，不在网页进程里当场算。

    冷快照由大屏后台进程按时间算好覆盖；发布、重启后头一份出来前，网页统一回“××正在算，算好自动换上”
    （内核 ``SnapshotPreparing``，网页入口回成 HTTP 202），页面下一轮再取。请求参数本来就不在快照里的查法
    （别的年份、别的天数）不走这里，照旧由读方当场算。
    """

    from backend.kernel.runtime.public import SnapshotPreparing

    row = await load_dashboard_snapshot_row(db, module_key)
    if row is None:
        raise SnapshotPreparing(label)
    return row


def snapshot_stale_after_seconds() -> int:
    return max(60, int(settings.dashboard_snapshot_stale_seconds or 600))


def snapshot_is_stale(row: Any) -> bool:
    age_seconds = (
        (utc_now() - row.generated_at).total_seconds()
        if row.generated_at
        else float("inf")
    )
    return age_seconds > snapshot_stale_after_seconds()


async def refresh_module_snapshot(module_key: str, compute: ComputePayload) -> dict[str, Any]:
    """重算一个模块并整份覆盖它的快照。"""

    async with read_request_scope(), AsyncSession() as session:
        payload_json = await compute(session)
    written_at = write_shared_cache(_KEY_PREFIX + module_key, payload_json)
    return {"status": "stored", "generated_at": written_at}


class SnapshotRefreshCursor:
    """记住每个快照上次什么时候算的：到点才重算，重的走共用节拍，单模块失败也记为已算（下一轮到点再试）。

    ``computers()`` 每轮返回企业的快照清单（模块启停随时生效）。本地日期变化全部重算。
    """

    def __init__(self, computers: Callable[[], dict[str, ComputePayload]],
                 marker: Callable[[], Any] | None = None) -> None:
        self.computers = computers
        self.marker = marker
        self.computed_at: dict[str, float] = {}
        self.computed_marker: dict[str, Any] = {}
        self.processed_local_date: str | None = None
        self.failed_modules: set[str] = set()
        from backend.kernel.runtime.public import BackgroundPacer

        self.pacer = BackgroundPacer(gap=2.0)
        self.cost: dict[str, float] = {}

    def _due(self, module_key: str, now: float) -> bool:
        last = self.computed_at.get(module_key)
        if last is None:
            return True
        if self.cost.get(module_key, 0.0) >= self.pacer.cheap_seconds and not self.pacer.ready():
            return False      # 重的刚算过一份：先攒着，到点再算
        if now - last < (HEAVY_REFRESH_SECONDS if self.cost.get(module_key, 0.0) >= HEAVY_SECONDS else REFRESH_SECONDS):
            return False
        if now - last >= UNCHANGED_REFRESH_SECONDS:
            return True
        # 夜里、没人改单时 ERPNext 不再被每分钟整读一遍（老库写入信号退役后改成按时间算，12-05 补上变动标记）。
        current = self._current_marker()
        return current is None or self.computed_marker.get(module_key) != current

    def _current_marker(self) -> Any:
        if self.marker is None:
            return None
        try:
            return self.marker()
        except Exception:
            logger.warning("Dashboard snapshot change marker unavailable", exc_info=True)
            return None

    async def refresh_if_dirty(self) -> dict[str, dict[str, Any]] | None:
        # 一轮共用一个只读范围（账本副本问“改过没有”一轮一次、同一份中间结果一轮算一次）。
        from backend.kernel.runtime.public import own_read_request_scope

        async with own_read_request_scope():
            return await self._refresh_round()

    async def _refresh_round(self) -> dict[str, dict[str, Any]] | None:
        local_date = datetime.now().date().isoformat()
        if local_date != self.processed_local_date:
            self.computed_at.clear()
            self.computed_marker.clear()
            self.processed_local_date = local_date
        computers = self.computers()
        results: dict[str, dict[str, Any]] = {}
        # 稳定排序保留首轮的依赖顺序，上次刷新时间相同的也按登记顺序。
        ordered_keys = sorted(
            computers,
            key=lambda key: (key in self.computed_at, self.computed_at.get(key, 0.0)),
        )
        for module_key in ordered_keys:
            if not self._due(module_key, time.monotonic()):
                continue
            token = _FAILED_SNAPSHOTS.set(frozenset(self.failed_modules))
            marker = self._current_marker()      # 算之前取：算的过程中又变了，下一轮还会再算
            started = time.monotonic()
            try:
                results[module_key] = await refresh_module_snapshot(module_key, computers[module_key])
                self.failed_modules.discard(module_key)
            except asyncio.CancelledError:
                raise
            except Exception as exc:
                self.failed_modules.add(module_key)
                logger.exception("Dashboard snapshot refresh failed: %s", module_key)
                results[module_key] = {"status": "error", "error": type(exc).__name__}
            finally:
                _FAILED_SNAPSHOTS.reset(token)
            cost = time.monotonic() - started
            self.cost[module_key] = cost
            self.pacer.spent(cost)
            self.computed_at[module_key] = time.monotonic()
            if module_key in self.failed_modules:
                self.computed_marker.pop(module_key, None)
            else:
                self.computed_marker[module_key] = marker
            results[module_key]["seconds"] = round(cost, 1)
        return results or None


async def snapshot_refresh_loop(
    computers: Callable[[], dict[str, ComputePayload]],
    *,
    poll_seconds: int | None = None,
    marker: Callable[[], Any] | None = None,
) -> None:
    """后台循环：每个冷页面快照到点就重算；没到点的整轮什么都不读。

    ``marker`` 是企业给的 ERPNext 变动标记（返回 None 表示还没连上）：标记没变就不重算，最多隔
    ``UNCHANGED_REFRESH_SECONDS`` 兜底一次。"""

    interval = min(10, max(2, int(poll_seconds or settings.dashboard_snapshot_poll_seconds or 3)))
    cursor = SnapshotRefreshCursor(computers, marker)
    while True:
        try:
            results = await cursor.refresh_if_dirty()
            if results:
                logger.info(
                    "Dashboard snapshots refreshed: %s",
                    {module_key: f"{result.get('status')} {result.get('seconds')}s" for module_key, result in results.items()},
                )
                # 重算的临时大对象已释放，把空出的堆还给系统，不留在常驻内存里。
                release_free_heap()
        except asyncio.CancelledError:
            raise
        except Exception:
            logger.exception("Dashboard snapshot refresh loop failed")
        await asyncio.sleep(interval)
