"""统一更正等 MCP 工具的宿主身份、站点停用配置和调用记录。"""

from __future__ import annotations

import json
import logging
import os
import re
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Callable, Coroutine, TYPE_CHECKING

from backend.config import settings
from backend.kernel.runtime.public import repository_root, site_config_value, stable_runtime_data_root
from .live_tool_relay import BizhubMcpError

logger = logging.getLogger(__name__)

if TYPE_CHECKING:
    from .bizhub_mcp_service import BizhubMcpTool


def host_identity(profile: str) -> tuple[str, list[str]]:
    if os.name == "nt":
        return os.getlogin(), [profile]
    from grp import getgrgid
    from pwd import getpwuid

    try:
        user = getpwuid(os.geteuid()).pw_name
    except KeyError:
        user = str(os.geteuid())
    roles = {profile}
    for gid in {*os.getgroups(), os.getegid()}:
        try:
            roles.add(getgrgid(gid).gr_name)
        except KeyError:
            roles.add(str(gid))
    return user, sorted(roles)


async def erp_identity() -> tuple[str, list[str]]:
    from backend.modules.platform.operations.public import ErpClient

    erp = ErpClient.from_settings()
    try:
        user = await erp.read_method_get("frappe.auth.get_logged_user")
        roles = await erp.read_method_get("frappe.core.doctype.user.user.get_current_user_roles")
    finally:
        await erp.close()
    if (not isinstance(user, str) or not user.strip() or user == "Guest"
            or not isinstance(roles, list) or not all(isinstance(role, str) for role in roles)):
        raise BizhubMcpError("tool_identity_unavailable", "无法确认工具账号及角色")
    return user, roles


def tool_access(profile: str, run_async: Callable[[Coroutine], Any]) -> tuple[dict, set[str]]:
    policy = site_config_value("mcp_tool_access", {})
    if not isinstance(policy, dict) or set(policy) - {"identity", "users", "roles"}:
        raise BizhubMcpError("invalid_tool_access", "工具开关配置格式有误")
    source = policy.get("identity", "host")
    if source == "erpnext":
        user, roles = run_async(erp_identity())
    elif source == "host":
        user, roles = host_identity(profile)
    else:
        raise BizhubMcpError("invalid_tool_access", "无法识别工具身份来源")
    disabled = set()
    for section, names in (("users", [user]), ("roles", roles)):
        rules = policy.get(section, {})
        if not isinstance(rules, dict):
            raise BizhubMcpError("invalid_tool_access", "工具开关应按账号或角色登记")
        for name in names:
            tools = rules.get(name, [])
            if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
                raise BizhubMcpError("invalid_tool_access", "停用工具应填工具名称清单")
            disabled.update(tools)
    return {"source": source, "user": user, "roles": roles}, disabled


def _audit_path() -> Path:
    configured = site_config_value("mcp_tool_audit_file")
    if configured:
        if not isinstance(configured, str):
            raise BizhubMcpError("invalid_tool_audit_path", "工具调用日志需要绝对路径")
        return Path(configured)
    if state := os.environ.get("XDG_STATE_HOME"):
        return Path(state) / "bizhub/mcp-tool-calls.jsonl"
    if data := os.environ.get("BIZHUB_DATA_DIR"):
        return Path(data) / "mcp-tool-calls.jsonl"
    return stable_runtime_data_root(
        repo_root=repository_root(),
        live_media_cache_root=settings.live_media_cache_root,
    ) / "mcp-tool-calls.jsonl"


def record_call(identity: dict | None, profile: str, surface: str, name: str, arguments: dict,
                declaration: BizhubMcpTool | None, decision: str, call_id: str, forwarded: bool) -> None:
    """先追加一条准入记录，再交给负责方；只记录登记过且适合留存的参数。"""
    properties = declaration.input_schema.get("properties", {}) if declaration else {}
    params = {}
    for key, spec in properties.items():
        if key not in arguments:
            continue
        value = arguments[key]
        # 自由文本、嵌套补丁、凭据均可能包含原文。枚举只记登记中的值，未知键不落盘。
        safe = (not re.search(r"passw|passwd|pwd|secret|token|api.?key|cookie|auth|credential", key, re.I)
                and (value in spec.get("enum", ()) or (spec.get("type") == "boolean" and type(value) is bool)
                     or (spec.get("type") == "integer" and type(value) is int)))
        params[key] = value if safe else "[redacted]"
    row = {"call_id": call_id, "event": "relay_execution" if forwarded else "tool_call",
           "time": datetime.now(UTC).isoformat(), "identity": identity, "profile": profile, "surface": surface,
           "tool": name if declaration else "[unregistered]", "arguments": params, "decision": decision}
    try:
        _append_audit(row)
    except (OSError, ValueError) as exc:
        preview = name == "duty_board" and arguments.get("action") == "next" and (
            arguments.get("preview") is True or arguments.get("preview_all") is True)
        if declaration is None or declaration.destructive or not (declaration.read_only or preview):
            raise
        logger.warning("只读工具审计记录写入失败，继续处理：tool=%s call_id=%s error=%s",
                       name, call_id, type(exc).__name__)


def _append_audit(row: dict) -> None:
    path = _audit_path()
    if not path.is_absolute():
        raise BizhubMcpError("invalid_tool_audit_path", "工具调用日志需要绝对路径")
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    flags = os.O_WRONLY | os.O_CREAT | os.O_APPEND | getattr(os, "O_NOFOLLOW", 0)
    with os.fdopen(os.open(path, flags, 0o600), "ab", buffering=0) as stream:
        line = (json.dumps(row, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")
        if stream.write(line) != len(line):
            raise OSError("工具调用记录未写完整")
