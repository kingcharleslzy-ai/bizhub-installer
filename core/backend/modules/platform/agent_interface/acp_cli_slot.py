"""Optional external CLI slot backed by official PyPI ``agent-client-protocol`` (Apache-2.0).

默认禁用（极轻无感模式），仅在显式配置 ``enabled=True`` 时经官方 ``acp.spawn_agent_process`` 启动外部 CLI
（``opencode`` / ``codex`` / ``gemini`` / ``claude``），并通过声明式只读权限回调拦截非只读工具与命令执行。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
import inspect
import os
from pathlib import Path
from typing import Any, Awaitable, Callable, Mapping, Sequence

# 仅透传外部 CLI 子进程必需的非密钥环境白名单（严禁把 live.env 里的数据库/业务密钥漏给子进程）：
# - 大小写 HTTP/HTTPS/ALL/NO_PROXY 用于受控局部出口与本机回环直连；
# - CODEX_HOME / CODEX_PATH / NO_BROWSER / INITIAL_AGENT_MODE 用于无头沙盒隔离持久化 OAuth 登录态与只读运行；
# - XDG_* / SSL_CERT_* 用于 ProtectHome=read-only 下的配置缓存目录与 TLS 证书路径。
DEFAULT_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "HOME",
    "LANG",
    "LC_ALL",
    "TERM",
    "TMPDIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
    "CODEX_HOME",
    "CODEX_PATH",
    "NO_BROWSER",
    "INITIAL_AGENT_MODE",
    "XDG_CONFIG_HOME",
    "XDG_CACHE_HOME",
    "XDG_STATE_HOME",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
)
_READONLY_PREFIXES: tuple[str, ...] = ("erp_", "read", "list", "get", "search", "count", "preview")


class AcpCliError(RuntimeError):
    """Base error for ACP CLI slot failures."""


class AcpCliDisabledError(AcpCliError):
    """Raised when attempting to execute an ACP profile that is disabled."""


class AcpCliTimeoutError(AcpCliError):
    """Raised when an ACP CLI session exceeds its timeout."""


@dataclass(frozen=True)
class AcpCliProfile:
    command: str
    args: tuple[str, ...] = ()
    env_allowlist: tuple[str, ...] = DEFAULT_ENV_ALLOWLIST
    timeout_seconds: float = 120.0
    enabled: bool = False
    name: str = "custom"


PRESET_ACP_PROFILES: Mapping[str, AcpCliProfile] = {
    "opencode": AcpCliProfile(name="opencode", command="opencode", args=("acp",)),
    "codex": AcpCliProfile(name="codex", command="codex-acp"),
    "gemini": AcpCliProfile(name="gemini", command="gemini", args=("--experimental-acp",)),
    "claude": AcpCliProfile(name="claude", command="claude-agent-acp"),
}


def resolve_acp_profile(
    preset_or_command: str,
    *,
    args: Sequence[str] = (),
    env_allowlist: Sequence[str] | None = None,
    timeout_seconds: float | None = None,
    enabled: bool = False,
) -> AcpCliProfile:
    key = str(preset_or_command or "").strip()
    if not key:
        raise AcpCliError("ACP profile name or command is required")
    base = PRESET_ACP_PROFILES.get(key.lower())
    if base is not None:
        return AcpCliProfile(
            name=base.name,
            command=base.command,
            args=tuple(args) if args else base.args,
            env_allowlist=tuple(env_allowlist) if env_allowlist is not None else base.env_allowlist,
            timeout_seconds=timeout_seconds if timeout_seconds is not None else base.timeout_seconds,
            enabled=enabled,
        )
    return AcpCliProfile(
        name="custom",
        command=key,
        args=tuple(args),
        env_allowlist=tuple(env_allowlist) if env_allowlist is not None else DEFAULT_ENV_ALLOWLIST,
        timeout_seconds=timeout_seconds if timeout_seconds is not None else 120.0,
        enabled=enabled,
    )


def acp_slot_status() -> dict[str, Any]:
    return {"enabled": False, "sdk": "agent-client-protocol", "presets": sorted(PRESET_ACP_PROFILES)}


@dataclass(frozen=True)
class AcpPermissionPolicy:
    """Permission gate for reverse ``session/request_permission`` calls.

    When ``allowed_exact_tools`` is non-empty, ONLY tool calls whose normalized
    tool name matches the exact allowlist (optionally prefixed with an allowed
    MCP server namespace such as ``server:tool`` or ``mcp__server__tool``) are
    approved; broad ``kind`` (``read``/``fetch``) and loose prefixes are NOT
    auto-approved.
    """

    allow_readonly: bool = True
    allowed_tool_prefixes: tuple[str, ...] = _READONLY_PREFIXES
    allowed_exact_tools: frozenset[str] = frozenset()
    allowed_mcp_servers: frozenset[str] = frozenset()

    def _matches_exact_tool(self, title: str) -> bool:
        clean = title.strip().lower()
        if not clean:
            return False
        exact = {item.strip().lower() for item in self.allowed_exact_tools if item.strip()}
        if clean in exact:
            return True
        servers = {s.strip().lower() for s in self.allowed_mcp_servers if s.strip()}
        for sep in (":", "/", "."):
            if sep in clean:
                prefix, _, tool = clean.partition(sep)
                if tool in exact and (not servers or prefix in servers):
                    return True
        if clean.startswith("mcp__"):
            rest = clean[5:]
            server, sep, tool = rest.partition("__")
            if sep and tool in exact and (not servers or server in servers):
                return True
        return False

    def is_safe_readonly(self, tool_call: Any) -> bool:
        kind = str(getattr(tool_call, "kind", "") or "").strip().lower()
        title = str(getattr(tool_call, "title", "") or "").strip().lower()
        if self.allowed_exact_tools:
            return self._matches_exact_tool(title)
        return self.allow_readonly and (
            kind in {"read", "search", "fetch"} or any(title.startswith(p) for p in self.allowed_tool_prefixes)
        )

    def decide(self, tool_call: Any, options: Sequence[Any]) -> tuple[Any, bool]:
        from acp.schema import AllowedOutcome, DeniedOutcome, RequestPermissionResponse

        safe = self.is_safe_readonly(tool_call)
        preferred = ("allow_once", "allow_always") if safe else ("reject_once", "reject_always")
        for wanted in preferred:
            for opt in options:
                if str(getattr(opt, "kind", "") or "").strip().lower() == wanted and getattr(opt, "option_id", None):
                    return RequestPermissionResponse(outcome=AllowedOutcome(option_id=str(opt.option_id))), safe
        return RequestPermissionResponse(outcome=DeniedOutcome()), False


@dataclass(frozen=True)
class AcpRunResult:
    session_id: str
    stop_reason: str
    output_text: str
    updates: list[dict[str, Any]] = field(default_factory=list)
    permission_decisions: list[dict[str, Any]] = field(default_factory=list)
    initialize_result: dict[str, Any] = field(default_factory=dict)


UpdateCallback = Callable[[dict[str, Any]], Awaitable[None] | None]


def _extract_update_text(update: Any) -> str:
    content = getattr(update, "content", None)
    if content is None:
        return ""
    if getattr(content, "type", None) == "text" and isinstance(getattr(content, "text", None), str):
        return str(content.text)
    if isinstance(content, list):
        return "".join(str(getattr(part, "text", "") or "") for part in content if getattr(part, "type", None) == "text")
    return ""


class AcpCliSlot:
    """Thin ACP client slot powered by official ``acp.spawn_agent_process``."""

    def __init__(self, profile: AcpCliProfile, *, permission_policy: AcpPermissionPolicy | None = None) -> None:
        self.profile = profile
        self.permission_policy = permission_policy or AcpPermissionPolicy()

    async def run_prompt(
        self,
        prompt: str,
        *,
        cwd: str | Path,
        mcp_servers: Sequence[Any] = (),
        on_update: UpdateCallback | None = None,
        extra_env: Mapping[str, str] | None = None,
    ) -> AcpRunResult:
        if not self.profile.enabled:
            raise AcpCliDisabledError(f"ACP CLI profile {self.profile.name!r} is disabled by default")

        import acp
        from acp.schema import ClientCapabilities, Implementation, TextContentBlock

        updates: list[dict[str, Any]] = []
        permission_decisions: list[dict[str, Any]] = []
        text_chunks: list[str] = []
        policy = self.permission_policy
        # Codex ACP sends the MCP identity at tool start and only the call id at approval.
        # Scope it to this prompt and session. Never infer permissions from the display text.
        pending_mcp: dict[tuple[str, str], str] = {}

        class _ReadonlyAcpClient:
            async def ext_notification(self, method: str, params: dict[str, Any]) -> None:
                if not method.endswith("/status_update"):
                    raise acp.RequestError.method_not_found(method)

            async def session_update(self, session_id: str, update: Any, **kwargs: Any) -> None:
                del kwargs
                payload = update.model_dump(by_alias=True, exclude_none=True) if hasattr(update, "model_dump") else {"raw": str(update)}
                updates.append(payload)
                if policy.allowed_exact_tools and (call_id := payload.get("toolCallId")):
                    key = (session_id, call_id)
                    start = payload.get("sessionUpdate") == "tool_call"
                    raw = payload.get("rawInput")
                    if start or raw is not None or payload.get("status") in {"completed", "failed"}:
                        pending_mcp.pop(key, None)
                    if (
                        start and payload.get("status") in {"pending", "in_progress"}
                        and (payload.get("_meta") or {}).get("is_mcp_tool_call") is True
                        and isinstance(raw, dict)
                        and isinstance(raw.get("server"), str) and raw["server"] in policy.allowed_mcp_servers
                        and isinstance(raw.get("tool"), str) and raw["tool"] in policy.allowed_exact_tools
                    ):
                        pending_mcp[key] = f"{raw['server']}:{raw['tool']}"
                if chunk := _extract_update_text(update):
                    text_chunks.append(chunk)
                if on_update is not None:
                    res = on_update(payload)
                    if inspect.isawaitable(res):
                        await res

            async def request_permission(self, session_id: str, tool_call: Any, options: list[Any], **kwargs: Any) -> Any:
                if kwargs.get("is_mcp_tool_approval") is True and policy.allowed_exact_tools:
                    title = pending_mcp.pop((session_id, tool_call.tool_call_id), "")
                    tool_call = tool_call.model_copy(update={"title": title})
                response, allowed = policy.decide(tool_call, options)
                permission_decisions.append({
                    "tool_call": tool_call.model_dump(by_alias=True, exclude_none=True) if hasattr(tool_call, "model_dump") else str(tool_call),
                    "allowed": allowed,
                    "decision": response.model_dump(by_alias=True, exclude_none=True),
                })
                return response

            async def write_text_file(self, *args: Any, **kwargs: Any) -> Any:
                raise acp.RequestError.method_not_found("fs/write_text_file")

            async def create_terminal(self, *args: Any, **kwargs: Any) -> Any:
                raise acp.RequestError.method_not_found("terminal/create")

        env = {k: os.environ[k] for k in self.profile.env_allowlist if k in os.environ}
        if extra_env:
            env.update({str(k): str(v) for k, v in extra_env.items()})
        resolved_cwd = str(Path(cwd).resolve())

        async def _execute() -> AcpRunResult:
            async with acp.spawn_agent_process(
                _ReadonlyAcpClient(),
                self.profile.command,
                *self.profile.args,
                env=env,
                cwd=resolved_cwd,
            ) as (conn, _proc):
                init_resp = await conn.initialize(
                    protocol_version=acp.PROTOCOL_VERSION,
                    client_capabilities=ClientCapabilities(),
                    client_info=Implementation(name="bizhub-team-slot", version="1.0.0"),
                )
                sess = await conn.new_session(cwd=resolved_cwd, mcp_servers=list(mcp_servers) if mcp_servers else None)
                prompt_resp = await conn.prompt(session_id=sess.session_id, prompt=[TextContentBlock(text=str(prompt))])
                return AcpRunResult(
                    session_id=str(sess.session_id),
                    stop_reason=str(getattr(prompt_resp, "stop_reason", "end_turn") or "end_turn"),
                    output_text="".join(text_chunks),
                    updates=updates,
                    permission_decisions=permission_decisions,
                    initialize_result=init_resp.model_dump(by_alias=True, exclude_none=True) if hasattr(init_resp, "model_dump") else {},
                )

        try:
            return await asyncio.wait_for(_execute(), timeout=self.profile.timeout_seconds)
        except asyncio.TimeoutError as exc:
            raise AcpCliTimeoutError(f"ACP CLI {self.profile.name!r} timed out after {self.profile.timeout_seconds}s") from exc
