"""ERPNext-native session compatibility shell (legacy business SQLite retired)."""

from __future__ import annotations

from typing import Any, Callable

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from .kernel.runtime.public import Base, CommittedRevisionSession

engine = None

# 老业务 SQLite 已退役：现役业务读写全走 ERPNext 原生单据与只读查账口。
# 保留未绑定引擎的 AsyncSession 工厂和空写锁占位入口，兼容仍接收 db: AsyncSession 的既有协调器签名。
async_session = async_sessionmaker(
    engine,
    class_=AsyncSession,
    sync_session_class=CommittedRevisionSession,
    expire_on_commit=False,
)


async def write_lock_held(db: AsyncSession) -> bool:
    return False


def note_external_call_in_write_lock(service: str, request: str) -> None:
    return None


def write_lock_read_memo() -> dict[str, Any] | None:
    return None


async def reuse_until_written(db: AsyncSession, key: Any, compute: Callable[[], Any]) -> Any:
    return await compute()


async def begin_write_transaction(db: AsyncSession) -> None:
    return None


async def get_db():
    """FastAPI dependency — yields an unbound async session placeholder."""
    async with async_session() as session:
        yield session


__all__ = [
    "Base",
    "async_session",
    "begin_write_transaction",
    "engine",
    "get_db",
    "note_external_call_in_write_lock",
    "reuse_until_written",
    "write_lock_held",
    "write_lock_read_memo",
]
