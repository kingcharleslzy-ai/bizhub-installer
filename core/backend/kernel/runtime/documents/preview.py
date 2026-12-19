"""“只预览”标记：预演一次写入时打开，外部账本（如 ERPNext）的写入看到它就只算不存。

本地写入靠保存点回滚就能撤掉，外部账本回滚不了，所以要在写之前就知道这是预演。
"""

from __future__ import annotations

from contextlib import asynccontextmanager, contextmanager
from contextvars import ContextVar
from typing import Any, AsyncIterator, Iterator

_PREVIEW_ONLY: ContextVar[bool] = ContextVar("bizhub_preview_only", default=False)
_READ_REQUEST: ContextVar[dict[str, Any] | None] = ContextVar("bizhub_read_request_cache", default=None)
_CURRENT_NAMES: ContextVar[bool] = ContextVar("bizhub_current_names", default=False)


@contextmanager
def preview_only() -> Iterator[None]:
    token = _PREVIEW_ONLY.set(True)
    try:
        yield
    finally:
        _PREVIEW_ONLY.reset(token)


def is_preview_only() -> bool:
    return _PREVIEW_ONLY.get()


@contextmanager
def current_names() -> Iterator[None]:
    """“现单号”标记：这段里给的外部账本单号都是从账本现选的（页面、总监卡片），原样用，
    不按换号前存下的原单号再翻（外部账本的原单号读法看到它就照原号用）。"""
    token = _CURRENT_NAMES.set(True)
    try:
        yield
    finally:
        _CURRENT_NAMES.reset(token)


def is_current_names() -> bool:
    return _CURRENT_NAMES.get()


@asynccontextmanager
async def read_request_scope(*, follow_external: bool = False) -> AsyncIterator[None]:
    """只读范围（网页查看请求 GET/HEAD、后台快照重算这类）：给各模块一份这次共用的读缓存（同一份读数只取一次）。
    结束即丢，不跨请求；范围里要写的模块自己负责在写时作废它那一份。已经在只读范围里就沿用外面那一份。

    ``follow_external``：这次读不能比外部账本此刻落后（比如读单认刚入库的晶体）——在缓存里记 ``follow_external_reads``，
    各外部账本的只读副本在这次范围里第一次被读之前，先向它那边跟一次改动，不按平时的间隔省掉。"""
    outer = _READ_REQUEST.get()
    if outer is not None:
        if follow_external:
            outer["follow_external_reads"] = True
        yield
        return
    token = _READ_REQUEST.set({"follow_external_reads": True} if follow_external else {})
    try:
        yield
    finally:
        _READ_REQUEST.reset(token)


def read_request_cache() -> dict[str, Any] | None:
    return _READ_REQUEST.get()


@asynccontextmanager
async def own_read_request_scope() -> AsyncIterator[None]:
    """后台补算用自己的一份只读范围：不沿用发起它的那次请求（请求结束后那份就不该再用）。"""
    token = _READ_REQUEST.set({})
    try:
        yield
    finally:
        _READ_REQUEST.reset(token)


__all__ = ["current_names", "is_current_names", "is_preview_only", "own_read_request_scope", "preview_only",
           "read_request_cache", "read_request_scope"]
