from __future__ import annotations

import asyncio
import hashlib
import json
import logging
import re
import zlib
from contextvars import ContextVar
from collections.abc import Awaitable, Callable
from copy import deepcopy
from dataclasses import dataclass
from datetime import date, datetime, timezone
from time import monotonic
from typing import Any

from sqlalchemy import event, text
from sqlalchemy.exc import OperationalError
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

logger = logging.getLogger(__name__)


@dataclass
class ReadModelCacheEntry:
    expires_at: float
    value: Any
    computed_at: str = ""


def _now_text() -> str:
    return datetime.now(timezone.utc).isoformat(timespec="seconds")


def note_computed_at(computed_at: str | datetime | None) -> None:
    """这次请求用到的算出结果里最早那份的计算时刻（UTC），网页中间层放进响应头，页面显示“算于几点几分”。
    存在库里的快照传它的生成时刻（不带时区的按 UTC）。"""

    if not computed_at:
        return
    if isinstance(computed_at, datetime):
        moment = computed_at if computed_at.tzinfo else computed_at.replace(tzinfo=timezone.utc)
        computed_at = moment.astimezone(timezone.utc).isoformat(timespec="seconds")
    from .documents.preview import read_request_cache

    cache = read_request_cache()
    if cache is not None and (not cache.get("computed_at") or computed_at < cache["computed_at"]):
        cache["computed_at"] = computed_at


class AsyncReadModelCache:
    """Small process-local TTL cache with request coalescing.

    Callers keep the cross-process business-data version as the final cache-key
    element. Replacing that version evicts the prior logical entry instead of
    accumulating stale snapshots.
    """

    def __init__(self, *, max_entries: int = 64) -> None:
        self.max_entries = max_entries
        self.values: dict[tuple[Any, ...], ReadModelCacheEntry] = {}
        self.inflight: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
        # Latest completed value per logical key (key without its version),
        # stamped with its compute start; see ``latest_or_refresh``.
        self.latest: dict[tuple[Any, ...], tuple[float, Any, str]] = {}
        self.refreshing: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
        # clear() 之后，清之前就开始的计算算完不再存回（不然写入前的旧值又被放回来）。
        self.generation = 0

    def get(self, key: tuple[Any, ...]) -> Any | None:
        entry = self.values.get(key)
        if entry is None:
            return None
        if entry.expires_at <= monotonic():
            self.values.pop(key, None)
            return None
        note_computed_at(entry.computed_at)
        return deepcopy(entry.value)

    def set(self, key: tuple[Any, ...], value: Any, ttl_seconds: int, *, computed_at: str | None = None) -> None:
        now = monotonic()
        logical_prefix = key[:-1]
        for existing_key, entry in list(self.values.items()):
            if entry.expires_at <= now or existing_key[:-1] == logical_prefix:
                self.values.pop(existing_key, None)
        self.values[key] = ReadModelCacheEntry(
            expires_at=now + ttl_seconds,
            value=deepcopy(value),
            computed_at=computed_at or _now_text(),
        )
        if len(self.values) > self.max_entries:
            oldest = sorted(
                self.values,
                key=lambda item: self.values[item].expires_at,
            )
            for stale_key in oldest[: len(self.values) - self.max_entries]:
                self.values.pop(stale_key, None)

    async def singleflight(
        self,
        cache_key: tuple[Any, ...],
        compute: Callable[[], Awaitable[Any]],
        *,
        detached: bool = False,
    ) -> Any:
        """``detached``：计算用的是它自己开的会话（不借发起方的），发起方被取消也让它算完、存进缓存。"""
        cached = self.get(cache_key)
        if cached is not None:
            return cached

        loop = asyncio.get_running_loop()
        inflight_key = (*cache_key, "loop", id(loop))
        while True:
            task = self.inflight.get(inflight_key)
            owner = task is None
            if owner:
                task = loop.create_task(compute())
                self.inflight[inflight_key] = task

                def release(done_task: asyncio.Task[Any]) -> None:
                    if self.inflight.get(inflight_key) is done_task:
                        self.inflight.pop(inflight_key, None)

                task.add_done_callback(release)
            try:
                return deepcopy(await asyncio.shield(task))
            except asyncio.CancelledError:
                # 计算闭包借的是发起方的会话：发起方被取消（超时、请求断开）后会话随即关闭或另作他用，
                # 计算不能再拿着它跑，跟着停。别的等待方不是自己被取消的，就用自己的计算重来一次。
                if owner:
                    if not detached:
                        task.cancel()
                    raise
                current = asyncio.current_task()
                if task.cancelled() and current is not None and not current.cancelling():
                    if self.inflight.get(inflight_key) is task:
                        self.inflight.pop(inflight_key, None)
                    continue
                raise

    async def latest_or_refresh(
        self,
        cache_key: tuple[Any, ...],
        compute: Callable[[Any], Awaitable[Any]],
        *,
        db: Any,
        ttl_seconds: int,
        max_stale_seconds: float,
        refresh_delay_seconds: float = 5.0,
        allow_stale: bool = True,
    ) -> Any:
        """Serve the latest completed value while one background refresh catches up.

        The cross-process version marker moves on every SQLite write (worker
        heartbeats and derived projections included), so an exact-version key
        almost never served a dashboard poll and each refresh recomputed
        seconds of CPU-bound work on the shared event loop. A reader instead
        gets the newest completed value (never older than ``max_stale_seconds``
        and never older than one already served); a stale one schedules a
        single delayed refresh on its own session. ``clear()`` (committed
        writes in this process) forces the next read to recompute; callers
        that act on the result (lifecycle writers) pass ``allow_stale=False``.
        """

        logical_key = cache_key[:-1]

        async def compute_and_store(session: Any) -> Any:
            started, started_at, generation = monotonic(), _now_text(), self.generation
            value = await compute(session)
            if generation == self.generation:
                self.set(cache_key, value, ttl_seconds, computed_at=started_at)
                previous = self.latest.get(logical_key)
                if previous is None or previous[0] < started:
                    self.latest[logical_key] = (started, deepcopy(value), started_at)
            note_computed_at(started_at)
            return value

        cached = self.get(cache_key)
        if cached is not None:
            return cached
        latest = self.latest.get(logical_key)
        bind = getattr(db, "bind", None)
        if not allow_stale or not isinstance(bind, AsyncEngine):
            return await self.singleflight(cache_key, lambda: compute_and_store(db))
        if latest is None or monotonic() - latest[0] > max_stale_seconds:
            # 没有能用的结果：在自己开的会话上算，页面等不及放弃了它也照样算完、存下，下一次直接用。
            async def cold() -> Any:
                async with AsyncSession(bind=bind, expire_on_commit=False) as own:
                    try:
                        return await compute_and_store(own)
                    finally:
                        await own.rollback()

            return await self.singleflight(cache_key, cold, detached=True)
        refreshing = self.refreshing.get(logical_key)
        if monotonic() - latest[0] > ttl_seconds and (refreshing is None or refreshing.done()):

            async def refresh() -> None:
                # Let the page's sibling requests finish first; the request
                # session ends with the request, so refresh on its own.
                await asyncio.sleep(refresh_delay_seconds)
                async with AsyncSession(bind=bind, expire_on_commit=False) as own:
                    try:
                        await compute_and_store(own)
                    except Exception:
                        logger.exception("read model background refresh failed: %s", logical_key[:1])
                    finally:
                        await own.rollback()

            task = asyncio.get_running_loop().create_task(refresh())
            self.refreshing[logical_key] = task

            def release_refresh(done_task: asyncio.Task[Any]) -> None:
                # A finished refresh (success or logged failure) must not
                # linger in ``refreshing``: a failed one keeps its exception
                # traceback, which pins the compute frames — partial query
                # rows included — until the same logical key is polled again.
                # Mirrors ``singleflight``'s release callback.
                if self.refreshing.get(logical_key) is done_task:
                    self.refreshing.pop(logical_key, None)

            task.add_done_callback(release_refresh)
        note_computed_at(latest[2])
        return deepcopy(latest[1])

    def clear(self) -> None:
        self.generation += 1
        self.values.clear()
        self.latest.clear()


# ---------------------------------------------------------------- 给人看的算出结果：一个口径
# 所有者 11-16 定（“为什么不统一一个口径？”）：给人看的汇总、异常清单、审计、看板这类算出来的结果，一律
# 先给最近算好的一份（不论多早）＋后台在自己的会话里补算（同一份只算一次）＋本进程写过就作废；页面显示“算于几点几分”。
# 例外只有两类，在取数处写一句是哪一类：办事前的现场核对（候选、预览、可选项、权限）、本来就实时的（大屏、对话、推送）。
# 钱的数字照样走账本只读副本现读。每个结果只在这里登记类别和作废依据，不再各自定留多久。

SUMMARY = "summary"            # 给人看的算出结果：照上面的口径
LIVE_CHECK = "live_check"      # 办事前的现场核对：每次现算，不进这里
REALTIME = "realtime"          # 本来就实时：每次现算，不进这里
READ_MODEL_KINDS = (SUMMARY, LIVE_CHECK, REALTIME)

# 作废按读过的数据来：每份结果记下算它时读了哪些表、这些表当时的写入标记（业务写入同一事务里按表记的
# ``dashboard_snapshot_dirty``）；读的时候这些表没被写过就照用，写过了先给旧的、后台补算一次。不再“本进程任何一次写入就全作废”。
# 账本那边的改动（人在账本自带页面改单）没有本地写入标记：有人在看这页时，离上次算超过这个间隔就后台补一次。
# 没有老库、直读 ERPNext 的结果（会话不绑库）也走同一口径：读不到表写入标记，就只按这个间隔后台补；
# 本进程刚办完事由办事入口调 forget_summaries()，下次现算（12-05：老库退役后这一口径对 ERPNext 读数一直没生效，每次现算）。
SUMMARY_REFRESH_SECONDS = 30
# 直读 ERPNext 的结果带了变动标记（调用方跟着 ERPNext 单据通知）时，标记没变就不补算；但最多隔这么久照样补一次，
# 免得标记没覆盖到的来源（本机状态文件之类）一直不换。
SUMMARY_UNCHANGED_REFRESH_SECONDS = 300
_MARKER = "__erpnext_change_marker__"
_SUMMARY_MAX_ENTRIES = 256
# 重启后不冷算（#3693）：声明了 survives_restart 的读口，每算好一份同时存进进程共用缓存
# （kernel.runtime.shared_cache，键 read_summary.<读口>.<键摘要>）；网页进程重启后内存里没有时，先给存着的那份、
# 后台马上补算，不再让第一位读者等现算。为什么：12-07 18:23～12-08 12:41 后端发版重启 18 次，每次电脑端都有
# 2～5 次待办队列读要等 5～14 秒（#3693 评论 7506718781）；大屏先给上一份所有者 12-05 已同意（可晚一两分钟）。
# 存着的超过这么久就不用了（夜里没人看、早上第一次重启照旧现算，免得给太旧的数）。
SUMMARY_PERSISTED_MAX_AGE_SECONDS = 15 * 60
_PERSIST_PREFIX = "read_summary."
_PERSISTED_MARKER = object()    # 从磁盘接回的那份：标记永远对不上，第一次读就后台补算
_PERSIST_PRUNE_EVERY = 100
_PERSIST_WRITES = 0


@dataclass(frozen=True)
class ReadModelSpec:
    name: str
    kind: str
    invalidated_by: str     # 按什么作废，给人看的一句话
    survives_restart: bool = False      # 重启后先给存着的上一份（见 SUMMARY_PERSISTED_MAX_AGE_SECONDS）
    value_type: Any = None              # 存着的那份接回时按它校验重建（pydantic 模型）；对不上就当没有、现算


@dataclass
class _SummaryEntry:
    started: float
    started_at: str
    value: Any
    marks: dict[str, str | None]       # 读过的表 → 算之前它的写入标记


_READ_MODELS: dict[str, ReadModelSpec] = {}
_SUMMARY_ENTRIES: dict[tuple[Any, ...], _SummaryEntry] = {}
_SUMMARY_REFRESHING: dict[tuple[Any, ...], asyncio.Task[Any]] = {}
_SUMMARY_COMPUTES = AsyncReadModelCache(max_entries=8)   # 只用它的“同时来的只算一次”
_SUMMARY_TABLES: ContextVar[set[str] | None] = ContextVar("summary_read_tables", default=None)
_SUMMARY_GENERATION = 0     # forget_summaries() 前进：作废之前就开始的补算算完不再存回
_TABLE_RE = re.compile(r'\b(?:FROM|JOIN)\s+["`\[]?([A-Za-z_][A-Za-z0-9_]*)', re.IGNORECASE)


def _collect_summary_tables(conn, cursor, statement, parameters, context, executemany) -> None:
    tables = _SUMMARY_TABLES.get()
    if tables is not None:
        tables.update(name.lower() for name in _TABLE_RE.findall(statement or ""))


async def _table_marks(bind: Any) -> dict[int, str]:
    async with AsyncSession(bind=bind) as session:
        try:
            rows = (await session.execute(text("SELECT id, marked_at FROM dashboard_snapshot_dirty"))).all()
        except OperationalError:
            return {}
    return {int(row[0]): str(row[1]) for row in rows}


def _mark_of(marks: dict[int, str], table: str) -> str | None:
    return marks.get(zlib.crc32(table.encode()))


def register_read_model(name: str, *, kind: str, invalidated_by: str, survives_restart: bool = False,
                        value_type: Any = None) -> ReadModelSpec:
    if kind not in READ_MODEL_KINDS:
        raise ValueError(f"read model kind must be one of {READ_MODEL_KINDS}: {kind}")
    if survives_restart and kind != SUMMARY:
        raise ValueError(f"only summary read models can survive a restart: {name}")
    spec = _READ_MODELS.get(name)
    declared = (kind, invalidated_by, survives_restart, value_type)
    if spec is not None and (spec.kind, spec.invalidated_by, spec.survives_restart, spec.value_type) != declared:
        raise ValueError(f"read model {name} registered twice with different declarations")
    spec = _READ_MODELS[name] = ReadModelSpec(name=name, kind=kind, invalidated_by=invalidated_by,
                                              survives_restart=survives_restart, value_type=value_type)
    return spec


def registered_read_models() -> dict[str, ReadModelSpec]:
    return dict(_READ_MODELS)


async def _compute_summary(logical: tuple[Any, ...], compute: Callable[[Any], Awaitable[Any]], bind: Any,
                           marker: Any = None) -> _SummaryEntry:
    """在自己的会话、自己的只读范围里算一份并记下读过的表（发起的页面走了也算完）。"""

    from .documents.preview import own_read_request_scope, read_request_cache

    started, started_at, generation = monotonic(), _now_text(), _SUMMARY_GENERATION
    if bind is None:
        # 直读 ERPNext：没有表写入标记可记，用不绑库的会话，在自己的只读范围里算。
        async with AsyncSession(expire_on_commit=False) as own:
            async with own_read_request_scope():
                value = await compute(own)
                started_at = min(started_at, (read_request_cache() or {}).get("computed_at") or started_at)
        return _store_summary(logical, _SummaryEntry(started, started_at, deepcopy(value), {_MARKER: marker}), generation,
                              persist=True)
    marks = await _table_marks(bind)
    sync_engine = bind.sync_engine
    if not event.contains(sync_engine, "before_cursor_execute", _collect_summary_tables):
        event.listen(sync_engine, "before_cursor_execute", _collect_summary_tables)
    tables: set[str] = set()
    token = _SUMMARY_TABLES.set(tables)
    try:
        async with AsyncSession(bind=bind, expire_on_commit=False) as own:
            try:
                async with own_read_request_scope():
                    value = await compute(own)
                    started_at = min(started_at, (read_request_cache() or {}).get("computed_at") or started_at)
            finally:
                await own.rollback()
    finally:
        _SUMMARY_TABLES.reset(token)
    entry = _SummaryEntry(started, started_at, deepcopy(value), {table: _mark_of(marks, table) for table in tables})
    return _store_summary(logical, entry, generation)


def _store_summary(logical: tuple[Any, ...], entry: _SummaryEntry, generation: int, *,
                   persist: bool = False) -> _SummaryEntry:
    previous = _SUMMARY_ENTRIES.get(logical)
    if generation == _SUMMARY_GENERATION and (previous is None or previous.started < entry.started):
        _SUMMARY_ENTRIES[logical] = entry
        while len(_SUMMARY_ENTRIES) > _SUMMARY_MAX_ENTRIES:
            oldest = min(_SUMMARY_ENTRIES, key=lambda item: _SUMMARY_ENTRIES[item].started)
            _SUMMARY_ENTRIES.pop(oldest, None)
        if persist:
            _persist_summary(logical, entry)
    return entry


def _canonical(value: Any) -> Any:
    """键里的值换成跨进程不变的样子：集合按内容排序（集合的遍历次序每个进程不同），日期写成文字。
    认不出的类型（比如对象本身）报 TypeError，这种键不落盘。"""

    if value is None or isinstance(value, (bool, int, float, str)):
        return value
    if isinstance(value, (set, frozenset)):
        return sorted((_canonical(item) for item in value), key=lambda item: json.dumps(item, ensure_ascii=False))
    if isinstance(value, (tuple, list)):
        return [_canonical(item) for item in value]
    if isinstance(value, (date, datetime)):
        return value.isoformat()
    raise TypeError(f"read summary key part is not persistable: {type(value).__name__}")


def _persisted_key(logical: tuple[Any, ...]) -> str | None:
    spec = _READ_MODELS.get(logical[0])
    if spec is None or not spec.survives_restart:
        return None
    try:
        canonical = json.dumps(_canonical(logical), ensure_ascii=False, sort_keys=True)
    except (TypeError, ValueError):
        return None
    return f"{_PERSIST_PREFIX}{spec.name}.{hashlib.sha256(canonical.encode('utf-8')).hexdigest()[:32]}"


def _persist_summary(logical: tuple[Any, ...], entry: _SummaryEntry) -> None:
    global _PERSIST_WRITES

    key = _persisted_key(logical)
    if key is None:
        return
    from pydantic_core import to_jsonable_python

    from .shared_cache import drop_shared_cache, write_shared_cache

    try:
        write_shared_cache(key, {"started_at": entry.started_at, "value": to_jsonable_python(entry.value)})
        _PERSIST_WRITES += 1
        if _PERSIST_WRITES % _PERSIST_PRUNE_EVERY == 1:
            # 换了参数、换了人的旧键不会再被读到：只留最近这么多份（和内存里一样多）。
            drop_shared_cache(_PERSIST_PREFIX, keep=_SUMMARY_MAX_ENTRIES)
    except Exception:
        # 落盘只为重启后先有一份可给；写不成不影响这次读。
        logger.warning("summary read model persist failed: %s", logical[:1], exc_info=True)


def _load_persisted_summary(logical: tuple[Any, ...]) -> _SummaryEntry | None:
    """重启后（或内存里被挤掉后）接回存着的上一份；没有、太旧、按现在的程序校验不过都当没有。"""

    key = _persisted_key(logical)
    if key is None:
        return None
    from .shared_cache import read_shared_cache

    stored = read_shared_cache(key)
    if stored is None:
        return None
    payload, written_at = stored
    age = (datetime.now(timezone.utc) - written_at).total_seconds()
    if not isinstance(payload, dict) or "value" not in payload or not 0 <= age <= SUMMARY_PERSISTED_MAX_AGE_SECONDS:
        return None
    spec = _READ_MODELS[logical[0]]
    try:
        value = payload["value"] if spec.value_type is None else spec.value_type.model_validate(payload["value"])
    except Exception:
        # 发版改了结果的样子：旧的那份对不上新程序，照旧现算。
        logger.info("persisted summary no longer fits, recomputing: %s", logical[:1])
        return None
    started_at = str(payload.get("started_at") or written_at.isoformat(timespec="seconds"))
    # 算的时刻当成早就该补：这次先给它，同时后台补算；补好的那份（开始得更晚）自然换上。
    return _SummaryEntry(monotonic() - SUMMARY_UNCHANGED_REFRESH_SECONDS - 1, started_at, value,
                         {_MARKER: _PERSISTED_MARKER})


def forget_summaries(*names: str) -> None:
    """本进程刚办完事：这几种结果（不给名字就是全部）下次现算，不再先给旧的。
    直读 ERPNext 的结果没有表写入标记，办事入口写完调它，等同老库那边的“本进程写过就作废”。"""

    global _SUMMARY_GENERATION
    _SUMMARY_GENERATION += 1
    for logical in [key for key in _SUMMARY_ENTRIES if not names or key[0] in names]:
        _SUMMARY_ENTRIES.pop(logical, None)
    # 落盘的那份一起作废：否则办完事紧接着重启，会先给办事之前的数。
    from .shared_cache import drop_shared_cache

    for prefix in [f"{_PERSIST_PREFIX}{name}." for name in names] or [_PERSIST_PREFIX]:
        drop_shared_cache(prefix)


def _refresh_in_background(logical: tuple[Any, ...], compute: Callable[[Any], Awaitable[Any]], bind: Any,
                           marker: Any = None) -> None:
    running = _SUMMARY_REFRESHING.get(logical)
    if running is not None and not running.done():
        return

    async def refresh() -> None:
        try:
            await _SUMMARY_COMPUTES.singleflight((*logical, _SUMMARY_GENERATION),
                                                 lambda: _compute_summary(logical, compute, bind, marker), detached=True)
        except Exception:
            logger.exception("summary read model background refresh failed: %s", logical[:1])

    task = asyncio.get_running_loop().create_task(refresh())
    _SUMMARY_REFRESHING[logical] = task
    task.add_done_callback(lambda done: _SUMMARY_REFRESHING.pop(logical, None)
                           if _SUMMARY_REFRESHING.get(logical) is done else None)


async def read_summary(spec: ReadModelSpec, key: tuple[Any, ...], compute: Callable[[Any], Awaitable[Any]], *, db: Any,
                       marker: Any = None) -> Any:
    """按统一口径读一份给人看的算出结果。``key`` 要含影响结果的一切（参数、权限范围）；``compute(session)`` 只读。
    ``marker``：直读 ERPNext 时可给一个“ERPNext 单据变动标记”（还不知道就给 None），标记没变就不按间隔补算。"""

    if spec.kind != SUMMARY:
        raise ValueError(f"{spec.name} is {spec.kind}; only summary read models are cached")
    bind = getattr(db, "bind", None)
    if bind is None and (db is None or isinstance(db, AsyncSession)):
        # 直读 ERPNext（会话不绑库）：先给最近一份，离上次算超过间隔就后台补一次，同一份同时只算一次。
        logical = (spec.name, *key)
        entry = _SUMMARY_ENTRIES.get(logical)
        if entry is None and (entry := _load_persisted_summary(logical)) is not None:
            # 重启后先给存着的上一份，后台马上补算。
            _store_summary(logical, entry, _SUMMARY_GENERATION)
            _refresh_in_background(logical, compute, None, marker)
        elif entry is None:
            # 同一份同时只算一次；作废（forget_summaries）之前就开始的那次不合用。
            entry = await _SUMMARY_COMPUTES.singleflight(
                (*logical, _SUMMARY_GENERATION), lambda: _compute_summary(logical, compute, None, marker), detached=True)
        else:
            age = monotonic() - entry.started
            changed = marker is None or entry.marks.get(_MARKER) != marker
            if age > SUMMARY_REFRESH_SECONDS and (changed or age > SUMMARY_UNCHANGED_REFRESH_SECONDS):
                _refresh_in_background(logical, compute, None, marker)
        note_computed_at(entry.started_at)
        return deepcopy(entry.value)
    if not isinstance(bind, AsyncEngine):
        return await compute(db)            # 测试替身、内存库：现算
    from .cache_invalidation_service import business_data_cache_scope

    logical = (spec.name, business_data_cache_scope(db), *key)
    entry = _SUMMARY_ENTRIES.get(logical)
    if entry is None:
        entry = await _SUMMARY_COMPUTES.singleflight(logical, lambda: _compute_summary(logical, compute, bind), detached=True)
    else:
        marks = await _table_marks(bind)
        written = any(_mark_of(marks, table) != mark for table, mark in entry.marks.items())
        if written or monotonic() - entry.started > SUMMARY_REFRESH_SECONDS:
            _refresh_in_background(logical, compute, bind)
    note_computed_at(entry.started_at)
    return deepcopy(entry.value)


# ---------------------------------------------------------------- 同一次只读里只算一次（另一类：请求结束就丢）
# 给办事、快照计算、读单智能体这类要当下数的读者：一次网页查看或一轮快照重算里，同一份中间结果只算一次；
# 不跨请求、不定留多久。给人看的整页结果在网页那一层走 read_summary。

def read_memo(name: str) -> dict[Any, Any] | None:
    """这次只读范围里名叫 ``name`` 的备忘（不在只读范围里返回 None，调用方现算）。"""

    from .documents.preview import read_request_cache

    cache = read_request_cache()
    return cache.setdefault(("read_memo", name), {}) if cache is not None else None


async def once_per_read(name: str, key: Any, compute: Callable[[], Awaitable[Any]]) -> Any:
    memo = read_memo(name)
    if memo is None:
        return await compute()
    if key not in memo:
        memo[key] = await compute()
    return deepcopy(memo[key])
