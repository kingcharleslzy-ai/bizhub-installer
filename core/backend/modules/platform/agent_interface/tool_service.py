"""值班台工具的本机服务：常驻后台进程里开一个只给本机同一用户用的套接字，值班台经 SSH 直接问它。

原来值班台每调一次腾讯机上的工具（任务板、跑公司工具、查业务事实），都要在腾讯机上新起一整套程序
（150～250 MB、导入一遍后端），两个值班同时跑就是两份。现在由已经在跑的后台进程接着办：
每次一个请求（一行 JSON），按请求里的档位、界面和工具在本进程里执行，回一行 JSON：
``{"v": 2, "returncode": ..., "stdout": ...}``，退出码和输出与 ``scripts/bizhub_mcp.py call-tool`` 一样。
接哪些工具不另列名单：就是工具登记里这个档位、这个界面有的工具；登记里没有的回 ``unserved``。
权限边界和原来一样是“能 SSH 登进腾讯机的这个用户”：套接字文件只有本用户可读写，不开网络端口、不另设口令。
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
from pathlib import Path
from typing import Any
from uuid import UUID

logger = logging.getLogger(__name__)

_MAX_REQUEST_BYTES = 4 * 1024 * 1024


def socket_path() -> Path:
    from backend.config import settings

    return Path(str(settings.duty_board_socket_path))


def _run_tool(profile: str, surface: str, tool: str, arguments: dict[str, Any], call_id: str | None = None) -> dict[str, Any]:
    """在线程里跑（工具自己会开事件循环）；退出码和输出照 ``scripts/bizhub_mcp.py call-tool``。"""

    from .bizhub_mcp_service import BizhubMcpError, BizhubMcpService

    def dump(payload: Any) -> str:
        return json.dumps(payload, ensure_ascii=False, indent=2, sort_keys=True, default=str)

    service = None
    try:
        service = BizhubMcpService(profile=profile, surface=surface)
        return {"v": 2, "returncode": 0, "stdout": dump(service.call_tool(
            tool, arguments, forwarded_call=UUID(call_id) if call_id else None))}
    except BizhubMcpError as exc:
        if exc.code == "unknown_tool" and service is not None and tool not in service._tools:
            return {"v": 2, "unserved": True}
        return {"v": 2, "returncode": 2, "stdout": dump(exc.to_dict())}


async def _handle(reader: asyncio.StreamReader, writer: asyncio.StreamWriter) -> None:
    try:
        request = json.loads(await reader.readline() or b"{}")
        arguments = request.get("arguments")
        if request.get("v") != 2 or not isinstance(arguments, dict):
            reply = {"v": 2, "unserved": True}
        else:
            reply = await asyncio.to_thread(
                _run_tool, str(request.get("profile") or ""), str(request.get("surface") or "all"),
                str(request.get("tool") or ""), arguments, request.get("call_id"))
    except Exception as exc:  # noqa: BLE001 - 一次请求出错只回给调用方，服务照常接下一个
        logger.exception("duty desk tool service request failed")
        reply = {"v": 2, "returncode": 1, "stdout": "", "stderr": f"{type(exc).__name__}: {exc}"[:2000]}
    try:
        writer.write(json.dumps(reply, ensure_ascii=False, default=str).encode() + b"\n")
        await writer.drain()
    finally:
        writer.close()


async def duty_board_service_job() -> None:
    """后台任务：在本机套接字上接值班台的工具调用，直到进程退出。"""

    # 本进程就是腾讯机上的执行端：和原来那条命令一样允许工具在本机执行（原命令同样设这个开关）。
    os.environ["BIZHUB_MCP_LOCAL_TARGET_ALLOWED"] = "1"
    path = socket_path()
    path.parent.mkdir(parents=True, exist_ok=True)
    path.unlink(missing_ok=True)
    server = await asyncio.start_unix_server(_handle, path=str(path), limit=_MAX_REQUEST_BYTES)
    os.chmod(path, 0o600)
    logger.info("duty desk tool service listening on %s", path)
    try:
        async with server:
            await server.serve_forever()
    finally:
        path.unlink(missing_ok=True)


__all__ = ["duty_board_service_job", "socket_path"]
