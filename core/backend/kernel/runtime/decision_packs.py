"""决定包执行的共用一段（主数据、销售、生长三个决定包脚本共用）：先读、再开锁写、写完当场提交。

- 推导、预演在开锁之前做完：一个普通会话读完就放手，和“只预演”走同一条路，不握写锁。
- 执行：每一份各开一次短写事务，经统一写锁入口（``begin_write_transaction``）开锁、带开锁记录（日志里看得到是谁握锁），
  写完当场提交。一份是整包；登记里声明了怎么拆（``split``）的包，按项拆开、一项一份。
- 登记里声明“本地只读、只写外部账本”（``writes_local=False``）的包，执行时不开本地写锁：它每一步都是一次账本请求、
  当场生效，不靠本地事务撤回；开着本地写锁去问账本，只会让读单、看板排队等超时。
- 执行时负责方照旧在锁里按自己的预演复核一遍；预演不是“可以”就不开锁。
- 一份不成就停在那一份：它自己整份撤回，前面已提交的保留（决定包都是按现状重推导、剩下的接着办），结果里写清办了几份。

新写本地要写的包照这条写（所有者 11-18 经总管定）：执行一份时只复核这一份自己的指纹，不在锁里重算全部预演、
不在锁里全量读回（提交后脚本会再读回一次）。不然拆成一项一份反而更慢：11-18 实测增值税发票补数包按张拆，
每张都在锁里重算全批，25 张合计握锁 708 秒，整包一份才 22 秒。
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager
from typing import Any


async def run_decision_pack(
    *,
    name: str,
    mode: str,
    derive: Callable[[Any], Awaitable[Any]],
    preview: Callable[[Any, Any], Awaitable[dict[str, Any]]],
    apply: Callable[[Any, Any], Awaitable[dict[str, Any]]],
    split: Callable[[Any], Sequence[Any]] | None = None,
    writes_local: bool = True,
    session_factory: Callable[[], AbstractAsyncContextManager] | None = None,
) -> tuple[dict[str, Any], Any]:
    """返回（结果, 推导出的包）。``mode`` 是 ``preview`` 或 ``apply``（读回各脚本自己办）。"""

    if session_factory is None:
        from backend.database import async_session

        session_factory = async_session

    async with session_factory() as db:
        pack = await derive(db)
        checked = await preview(db, pack)
        if db is not None:
            await db.rollback()      # 读完放手，后面每一份各自开锁
    if mode == "preview":
        return {**checked, "pack": name}, pack
    if checked.get("status") != "ready":
        return {**checked, "pack": name, "applied": False, "error": f"{name}_pack_blocked_by_driver"}, pack

    # 拆出来一项都没有（已经办完）也照整包交一次，由负责方自己回“没有要办的”。
    parts = (list(split(pack)) if split is not None else []) or [pack]
    done: list[dict[str, Any]] = []
    for part in parts:
        async with session_factory() as db:
            if writes_local:
                from backend.database import begin_write_transaction

                await begin_write_transaction(db)
            result = await apply(db, part)
            if not result.get("applied"):
                if db is not None:
                    await db.rollback()
                stopped = {**result, "pack": name, "applied": False}
                if done:
                    # 前面几份已经提交：不是“什么都没落”，照实说办到了第几份。
                    stopped.update(partially_applied=True, applied_parts=len(done), parts=len(parts))
                return stopped, pack
            if db is not None:
                await db.commit()
        done.append(result)
    if len(done) == 1:
        return {**done[0], "pack": name}, pack
    merged: dict[str, Any] = {**done[-1], "pack": name, "applied": True, "parts": len(done)}
    written = [item.get("written") for item in done]
    if all(isinstance(value, int) for value in written):
        merged["written"] = sum(written)
    return merged, pack


__all__ = ["run_decision_pack"]
