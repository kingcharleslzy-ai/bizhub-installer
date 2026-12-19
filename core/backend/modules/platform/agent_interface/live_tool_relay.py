"""MCP 线上转发：只依赖标准库。

线上工具（值班任务板、登记事实等）经 SSH 交给线上后台常驻的工具服务执行，转发只有这一处。
查现在的账不写 SQL：开发会话、值班台、读单、总监都用 ERPNext 官方查账工具（``platform.agent_runtime.erpnext_read_tools``）。
"""

from __future__ import annotations

import json
import os
import re
import shlex
import subprocess
from contextvars import ContextVar
from pathlib import Path
from typing import Any

from backend.kernel.runtime.public import site_config_value

TOOL_CALL_ID: ContextVar[str | None] = ContextVar("mcp_tool_call_id", default=None)
TOOL_SCHEMA_VERSION = "bizhub-mcp-tools.p1"
MAX_TEXT_CHARS = 20_000
# 读线上走哪台机、哪个后端目录由部署配置给出，代码里没有任何客户的默认值。
LIVE_READ_SSH_HOST_ENV = "BIZHUB_LIVE_READ_SSH_HOST"
LIVE_READ_BACKEND_ROOT_ENV = "BIZHUB_LIVE_READ_BACKEND_ROOT"


class BizhubMcpError(ValueError):
    """User-facing MCP adapter error with a stable code."""

    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message

    def to_dict(self) -> dict[str, str]:
        return {"error": self.code, "message": self.message}


def live_backend_root() -> str:
    """This deployment's live backend directory, or "" when it has none.

    The environment overrides the site configuration's ``deploy_root``.
    """

    value = os.environ.get(LIVE_READ_BACKEND_ROOT_ENV, "").strip() or str(site_config_value("deploy_root"))
    return value.strip().rstrip("/")


def live_read_target() -> tuple[str, str]:
    """(SSH host, backend root) of this deployment's live relay; stop when unset."""

    host = os.environ.get(LIVE_READ_SSH_HOST_ENV, "").strip() or str(site_config_value("live_ssh_host")).strip()
    root = live_backend_root()
    if not host or not root:
        raise BizhubMcpError(
            "live_read_not_configured",
            "本部署未配置线上读取：站点配置里没有 live_ssh_host 和 deploy_root（环境变量 "
            f"{LIVE_READ_SSH_HOST_ENV}、{LIVE_READ_BACKEND_ROOT_ENV} 可覆盖），不连任何线上机器。",
        )
    return host, root


def _truncate(text: str, limit: int = MAX_TEXT_CHARS) -> str:
    if len(text) <= limit:
        return text
    return f"{text[:limit]}... [truncated {len(text) - limit} chars]"


def _redact_text(text: str) -> str:
    text = re.sub(r"(?i)(authorization\s*[:=]\s*bearer\s+)[^\s]+", r"\1[redacted]", text)
    text = re.sub(r"(?i)((?:api[_-]?key|token|secret|cookie|password)\s*[:=]\s*)[^\s]+", r"\1[redacted]", text)
    return text


def relay_tencent_tool(
    tool: str,
    arguments: dict[str, Any],
    *,
    profile: str,
    cwd: Path,
    allow_subprocess: bool,
    surface: str = "all",
    timeout_seconds: int = 900,
    error_code: str = "tencent_tool_failed",
    invalid_code: str = "tencent_tool_invalid_output",
    planned: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """在线上机跑一个 MCP 工具的唯一入口：交给线上后台常驻进程里的工具服务（本机套接字），不另起整套程序。

    线上那头按登记的工具（同一档位、同一界面）在常驻进程里执行，参数里带 ``target=local``，不会再转一次；
    常驻服务没在跑（后台重启那几秒）就照实报错，不再整套起一次程序兜底。
    """

    from .tool_service_client import CLIENT_SOURCE

    host, root = live_read_target()
    request = json.dumps(
        {"v": 2, "tool": tool, "profile": profile, "surface": surface, "call_id": TOOL_CALL_ID.get(),
         "arguments": {**arguments, "target": "local"}},
        ensure_ascii=False, default=str,
    )
    command = [
        "ssh", host,
        f"python3 -c {shlex.quote(CLIENT_SOURCE)} {shlex.quote(f'{root}/runtime/duty-board.sock')} {shlex.quote(request)}",
    ]
    if not allow_subprocess:
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "status": "planned",
            "target": "tencent_live",
            "command": ["ssh", host, f"<{tool} on the live resident tool service>"],
            "database_downloaded": False,
            "note": "Set allow_subprocess=true to run this tool on the live machine through the resident tool service.",
            **(planned or {}),
        }
    completed = subprocess.run(
        command, cwd=cwd, stdin=subprocess.DEVNULL, capture_output=True, text=True, check=False,
        timeout=timeout_seconds,
    )
    if completed.returncode == 3:
        raise BizhubMcpError("live_tool_service_unavailable",
                             "线上后台的工具服务没在跑（多半正在重启），过一会再试")
    if completed.returncode != 0:
        raise BizhubMcpError(error_code, _truncate(_redact_text(completed.stderr or completed.stdout or "remote tool failed"), 2000))
    try:
        reply = json.loads(completed.stdout)
    except json.JSONDecodeError as exc:
        raise BizhubMcpError(invalid_code, _truncate(_redact_text(completed.stdout), 2000)) from exc
    if not isinstance(reply, dict) or reply.get("v") != 2:
        raise BizhubMcpError(invalid_code, "the live tool service did not answer a v2 reply")
    if reply.get("unserved"):
        raise BizhubMcpError("live_tool_not_registered", f"{tool} is not a registered tool for {profile}/{surface}")
    stdout = str(reply.get("stdout") or "")
    if int(reply.get("returncode") or 0) != 0:
        raise BizhubMcpError(error_code, _truncate(_redact_text(str(reply.get("stderr") or "") or stdout or "remote tool failed"), 2000))
    try:
        payload = json.loads(stdout)
    except json.JSONDecodeError as exc:
        raise BizhubMcpError(invalid_code, _truncate(_redact_text(stdout), 2000)) from exc
    if not isinstance(payload, dict):
        raise BizhubMcpError(invalid_code, "remote tool did not return an object")
    payload["target"] = "tencent_live"
    payload["database_downloaded"] = False
    return payload
