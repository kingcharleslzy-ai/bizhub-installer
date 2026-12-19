"""退不回来的外部写（比如在外部账本里改名合并），排到本地最外层提交前的最后一步。

负责方在自己的步骤里只登记“到时候要办的外部写”，不当场办：
- 最外层 ``commit`` 时，先把本地的都刷进库，再按登记顺序办这些外部写，都办成了才真正提交；
  哪一个办不成，这次提交失败、本地整笔不落盘；回滚之前再提交一律拒绝（不让只落本地这一半）。
- 登记它的那个保存点或整个事务回滚了，登记跟着扔掉，不会发出去。
- 同一个键的几处登记（``defer_external_batch``）提交前按登记顺序拼成一次外部写，外部那边一次请求、全成或全不成；
  哪一处所在的保存点回滚了，只扔掉那一处的内容。
- 只预览（不提交）时不登记、也不发。
- 事务一结束（提交、回滚、关会话），登记清空，同一会话的下一个事务不会带上上一次的。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Iterable
from dataclasses import dataclass
from typing import Any

from sqlalchemy import event
from sqlalchemy.orm import Session
from sqlalchemy.util import await_only

from .documents.preview import is_preview_only

_PENDING = "bizhub_external_writes_before_commit"
_FAILED = "bizhub_external_write_failed"


@dataclass(frozen=True)
class _Batch:
    key: str
    items: tuple[Any, ...]
    write: Callable[[list[Any]], Awaitable[None]]


def defer_external_write(db: Any, write: Callable[[], Awaitable[None]]) -> None:
    """登记一个退不回来的外部写：本地最外层提交前最后一步才办。``db`` 是业务会话。"""

    _register(db, write)


def defer_external_batch(db: Any, key: str, items: Iterable[Any],
                         write: Callable[[list[Any]], Awaitable[None]]) -> None:
    """登记要合办的外部写：同一事务里键相同的几处登记，提交前把各处 ``items`` 按登记顺序拼起来交给
    ``write`` 办一次（比如一件事先作废旧票、再开新票，账本那边一次请求全成或全不成）。"""

    items = tuple(items)
    if items:
        _register(db, _Batch(key, items, write))


def _register(db: Any, entry: Any) -> None:
    if is_preview_only():
        return
    session = getattr(db, "sync_session", db)
    # 记下登记时所在的保存点直到最外层事务：其中哪一层回滚，这条登记就作废。
    scopes = []
    transaction = session.get_nested_transaction() or session.get_transaction()
    while transaction is not None:
        scopes.append(transaction)
        transaction = transaction.parent
    session.info.setdefault(_PENDING, []).append((entry, tuple(scopes)))


@event.listens_for(Session, "before_commit")
def _run_external_writes(session: Session) -> None:
    if session.in_nested_transaction():
        return                      # 放开保存点不算提交
    if session.info.get(_FAILED):
        # 这个事务里有外部写没办成：调用方就算接住错误再提交，也不许把本地这半落盘，先整笔回滚。
        raise RuntimeError("external_write_failed_rollback_required")
    pending = session.info.pop(_PENDING, None)
    if not pending or is_preview_only():
        return
    session.flush()                 # 本地的先都刷进库：本地有一步不成，外部写就不会发
    merged: set[str] = set()
    for entry, _scopes in pending:
        if isinstance(entry, _Batch):
            if entry.key in merged:
                continue
            merged.add(entry.key)
            items = [item for other, _ in pending if isinstance(other, _Batch) and other.key == entry.key
                     for item in other.items]
            run = lambda entry=entry, items=items: entry.write(items)  # noqa: E731
        else:
            run = entry
        try:
            await_only(run())
        except BaseException:
            session.info[_FAILED] = True
            raise


@event.listens_for(Session, "after_soft_rollback")
def _drop_rolled_back_external_writes(session: Session, previous_transaction: Any) -> None:
    pending = session.info.get(_PENDING)
    if pending:
        session.info[_PENDING] = [item for item in pending if previous_transaction not in item[1]]


@event.listens_for(Session, "after_transaction_end")
def _forget_external_writes(session: Session, transaction: Any) -> None:
    if transaction.parent is None:
        session.info.pop(_PENDING, None)
        session.info.pop(_FAILED, None)


__all__ = ["defer_external_batch", "defer_external_write"]
