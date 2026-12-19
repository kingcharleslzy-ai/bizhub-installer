"""当前是哪个助手在办事（读单员工、总监……）：在助手的共用入口设一次，往下的调用和子任务自动带上。

内核只记“是谁”“替哪几条来源办”，不管拿它做什么；用到的平台模块各自按它取对应的账号（比如 ERPNext 客户端按它取钥匙）。
没设就是 None：值班台、页面、定时任务照旧用各自原来的账号。
"""

from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
from contextvars import ContextVar

_ACTING_AGENT: ContextVar[str | None] = ContextVar("bizhub_acting_agent", default=None)
_ACTING_SOURCES: ContextVar[tuple[str, ...]] = ContextVar("bizhub_acting_sources", default=())


@contextmanager
def acting_agent(name: str | None) -> Iterator[None]:
    """``None`` = 暂时不当任何助手（用平台自己的账号）：总监等只读助手办事途中要写平台自己的账（流程任务）时用。"""

    token = _ACTING_AGENT.set(None if name is None else str(name))
    try:
        yield
    finally:
        _ACTING_AGENT.reset(token)


def current_acting_agent() -> str | None:
    return _ACTING_AGENT.get()


@contextmanager
def acting_sources(refs) -> Iterator[None]:
    """这一段是替哪几条来源办的（如 ``wechat:<消息号>``）：读单把一条候选交负责方执行时设一次，写账口照它把记成的单挂回这几条。"""
    token = _ACTING_SOURCES.set(tuple(str(ref) for ref in refs or ()))
    try:
        yield
    finally:
        _ACTING_SOURCES.reset(token)


def current_acting_sources() -> tuple[str, ...]:
    return _ACTING_SOURCES.get()
