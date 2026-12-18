#!/usr/bin/env python3
"""Small stdio MCP bridge for one configured BizHub ERPNext + Generic BOS instance."""

from __future__ import annotations

import ipaddress
import json
import os
import platform
import shutil
import stat
import sys
from pathlib import Path
from typing import Any
from urllib.error import HTTPError, URLError
from urllib.parse import urljoin, urlparse
from urllib.request import HTTPRedirectHandler, Request, build_opener

SERVER_INFO = {"name": "bizhub-mcp", "version": "0.9.0"}
REPOSITORY_URL = "https://github.com/kingcharleslzy-ai/bizhub-bos"
RELEASE_TAG = "v0.9.0"
PROTOCOL_VERSION = "2024-11-05"
ACTION_NAMES = ["master_data", "inventory", "procurement", "sales"]
STATUS = {
    "maturity": "stable",
    "repository": REPOSITORY_URL,
    "release": RELEASE_TAG,
    "deployment_model": "one_company_one_instance",
    "supported_target": "Ubuntu 24.04 with Docker Engine and Docker Compose v2",
    "database": "MariaDB 11.8 (ERPNext)",
    "production_install_requires": [
        "pinned_release_verification",
        "target_preflight",
        "approved_plan_hash",
        "successful_install_verify",
        "verified_backup_and_restore",
    ],
    "arbitrary_shell": False,
    "arbitrary_url": False,
    "database_direct_write": False,
    "secret_values_in_tool_arguments": False,
}
QUESTION_STAGES: dict[str, dict[str, Any]] = {
    "deployment": {
        "questions": [
            {"id": "installation_goal", "question": "Is this a new installation or a migration?", "choices": ["new_install", "migration"]},
            {"id": "target", "question": "Will the Ubuntu 24.04 host be a cloud server or a 24/7 local Linux host?", "choices": ["cloud", "local_24x7"]},
        ],
        "next_stage": "access",
    },
    "access": {
        "questions": [
            {"id": "access", "question": "Use loopback-only access, a private address, an HTTPS domain, or Cloudflare Tunnel?", "choices": ["loopback", "private", "domain", "cloudflare"]},
        ],
        "next_stage": "company",
    },
    "company": {
        "questions": [
            {"id": "company", "question": "Provide legal/display name, timezone, currency, brand mark, and administrator username. Do not provide the password in chat."},
            {"id": "first_data", "question": "Which CSV, JSON, ERP, or API source should be mapped first after verification?"},
        ],
        "next_stage": None,
    },
}


def annotations(read_only: bool) -> dict[str, bool]:
    return {"readOnlyHint": read_only, "destructiveHint": False, "idempotentHint": read_only, "openWorldHint": False}


TOOLS = [
    {"name": "bizhub_bootstrap_status", "description": "Return the fixed release boundary and required deployment gates.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_bootstrap_questions", "description": "Return one short stage of the BizHub setup interview.", "inputSchema": {"type": "object", "properties": {"stage": {"type": "string", "enum": list(QUESTION_STAGES)}}, "required": ["stage"], "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_target_preflight", "description": "Return non-sensitive facts about this host before running bizhubctl preflight on the deployment target.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_instance_health", "description": "Read health from the one BizHub instance configured in the MCP environment.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_backup_status", "description": "Read site_stage (new_install, live, recovered_paused) and the separate local backup, offsite backup and restore drill status from the configured BizHub instance.", "inputSchema": {"type": "object", "properties": {}, "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_resource_query", "description": "Read one bounded ERPNext or Generic BOS resource projection from the configured BizHub instance.", "inputSchema": {"type": "object", "properties": {"resource": {"type": "string", "enum": ["locations", "sales", "procurement", "inventory", "rule_map", "bots", "profile"]}, "limit": {"type": "integer", "minimum": 1, "maximum": 500}}, "required": ["resource"], "additionalProperties": False}, "annotations": annotations(True)},
    {"name": "bizhub_action_preview", "description": "Preview one bounded business edit or action without writing state.", "inputSchema": {"type": "object", "properties": {"action": {"type": "string", "enum": ACTION_NAMES}, "data": {"type": "object"}}, "required": ["action", "data"], "additionalProperties": False}, "annotations": annotations(True)},
]


def tool_result(payload: Any, *, is_error: bool = False) -> dict[str, Any]:
    return {"content": [{"type": "text", "text": json.dumps(payload, ensure_ascii=False, sort_keys=True)}], "structuredContent": payload, "isError": is_error}


def error_result(code: str, **details: Any) -> dict[str, Any]:
    return tool_result({"error": code, **details}, is_error=True)


def validate_arguments(arguments: dict[str, Any], allowed: set[str], required: set[str] | None = None) -> dict[str, Any] | None:
    unexpected = sorted(set(arguments) - allowed)
    if unexpected:
        return error_result("unexpected_arguments", fields=unexpected)
    missing = sorted((required or set()) - set(arguments))
    if missing:
        return error_result("missing_arguments", fields=missing)
    return None


def target_preflight() -> dict[str, Any]:
    release: dict[str, str] = {}
    path = Path("/etc/os-release")
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            key, marker, value = line.partition("=")
            if marker:
                release[key] = value.strip().strip('"')
    return {
        "scope": "mcp_host_only",
        "os_family": platform.system().lower(),
        "os_release": {key: release.get(key, "") for key in ("ID", "VERSION_ID")},
        "architecture": platform.machine().lower(),
        "python_version": platform.python_version(),
        "disk_free_bytes": shutil.disk_usage(".").free,
        "docker_executable_present": shutil.which("docker") is not None,
        "target_verified": False,
        "next_action": "Run the pinned ./bizhubctl preflight on the actual Ubuntu target over the user's approved SSH session.",
    }


class _SameOriginRedirectHandler(HTTPRedirectHandler):
    def __init__(self, origin: tuple[str, str | None, int | None]) -> None:
        super().__init__()
        self.origin = origin

    def redirect_request(self, req: Request, fp: Any, code: int, msg: str, headers: Any, newurl: str) -> Request | None:
        resolved = urljoin(req.full_url, newurl)
        parsed = urlparse(resolved)
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        if (parsed.scheme, parsed.hostname, port) != self.origin or parsed.username or parsed.password:
            raise ValueError("cross-origin or scheme-downgrade redirect is forbidden")
        return super().redirect_request(req, fp, code, msg, headers, resolved)


def read_ai_token(raw_path: str) -> str:
    if not raw_path:
        raise ValueError("BIZHUB_AI_TOKEN_FILE must be configured outside tool arguments")
    if getattr(os, "O_NOFOLLOW", 0) == 0 and Path(raw_path).is_symlink():
        raise ValueError("BIZHUB_AI_TOKEN_FILE must be a readable regular file and not a symlink")
    flags = os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0) | getattr(os, "O_NONBLOCK", 0)
    try:
        fd = os.open(raw_path, flags)
    except OSError as exc:
        raise ValueError("BIZHUB_AI_TOKEN_FILE must be a readable regular file and not a symlink") from exc
    try:
        info = os.fstat(fd)
        if not stat.S_ISREG(info.st_mode):
            raise ValueError("BIZHUB_AI_TOKEN_FILE must be a regular file")
        if os.name == "posix":
            if info.st_mode & 0o077:
                raise ValueError("BIZHUB_AI_TOKEN_FILE must not be accessible by group or other users (require 0600)")
            if info.st_uid != os.geteuid():
                raise ValueError("BIZHUB_AI_TOKEN_FILE must be owned by the current user")
        if info.st_size <= 0 or info.st_size > 4096:
            raise ValueError("BIZHUB_AI_TOKEN_FILE has an invalid size")
        raw_bytes = os.read(fd, 4097)
        if not raw_bytes or len(raw_bytes) > 4096:
            raise ValueError("BIZHUB_AI_TOKEN_FILE has an invalid size")
        token = raw_bytes.decode("utf-8").strip()
    finally:
        os.close(fd)
    if token.lower().startswith("token "):
        token = token[6:].strip()
    key, sep, secret = token.partition(":")
    if not sep or not key or not secret or any(ch.isspace() or ord(ch) < 32 or ord(ch) == 127 for ch in token):
        raise ValueError("BIZHUB_AI_TOKEN_FILE must contain one <api_key>:<api_secret> credential")
    return f"{key}:{secret}"


class InstanceClient:
    def __init__(self) -> None:
        raw = os.getenv("BIZHUB_INSTANCE_URL", "").strip().rstrip("/")
        parsed = urlparse(raw)
        if parsed.scheme not in {"http", "https"} or not parsed.hostname or parsed.username or parsed.password or parsed.path not in {"", "/"} or parsed.query or parsed.fragment:
            raise ValueError("BIZHUB_INSTANCE_URL must be a fixed origin without credentials or path")
        if parsed.scheme == "http":
            try:
                address = ipaddress.ip_address(parsed.hostname)
            except ValueError as exc:
                raise ValueError("plain HTTP is allowed only for an explicit private or loopback IP") from exc
            if not (address.is_private or address.is_loopback):
                raise ValueError("plain HTTP is forbidden for public instance addresses")
        port = parsed.port or (443 if parsed.scheme == "https" else 80)
        self.base = raw + "/"
        self.token_file = os.getenv("BIZHUB_AI_TOKEN_FILE", "").strip()
        self.opener = build_opener(_SameOriginRedirectHandler((parsed.scheme, parsed.hostname, port)))

    def request(self, path: str, payload: dict[str, Any] | None = None, *, authenticate: bool = True) -> Any:
        if not (path.startswith("/api/") or path == "/backup-status.json") or "://" in path:
            raise ValueError("MCP endpoint is outside the fixed BizHub API")
        token = read_ai_token(self.token_file) if authenticate else None
        body = json.dumps(payload).encode() if payload is not None else None
        request = Request(urljoin(self.base, path.lstrip("/")), data=body, method="POST" if body is not None else "GET")
        request.add_header("Accept", "application/json")
        if token is not None:
            request.add_header("Authorization", f"token {token}")
        if body is not None:
            request.add_header("Content-Type", "application/json")
            request.add_header("X-BizHub-Request", "1")
        try:
            with self.opener.open(request, timeout=20) as response:
                return json.loads(response.read())
        except HTTPError as exc:
            detail = exc.read().decode("utf-8", errors="replace")[:4000]
            raise ValueError(f"BizHub API rejected the request ({exc.code}): {detail}") from exc
        except (URLError, OSError, json.JSONDecodeError) as exc:
            raise ValueError(f"BizHub instance request failed: {exc}") from exc


_CLIENT: InstanceClient | None = None


def instance_client() -> InstanceClient:
    global _CLIENT
    if _CLIENT is None:
        _CLIENT = InstanceClient()
    return _CLIENT


def handle_tool_call(params: Any) -> dict[str, Any]:
    if not isinstance(params, dict):
        return error_result("params_must_be_object")
    name = params.get("name")
    arguments = params.get("arguments") or {}
    if not isinstance(arguments, dict):
        return error_result("arguments_must_be_object")
    try:
        if name == "bizhub_bootstrap_status":
            error = validate_arguments(arguments, set())
            return error or tool_result(STATUS)
        if name == "bizhub_bootstrap_questions":
            error = validate_arguments(arguments, {"stage"}, {"stage"})
            if error:
                return error
            stage = arguments["stage"]
            return tool_result({"stage": stage, **QUESTION_STAGES[stage]}) if stage in QUESTION_STAGES else error_result("unknown_stage")
        if name == "bizhub_target_preflight":
            error = validate_arguments(arguments, set())
            return error or tool_result(target_preflight())
        if name == "bizhub_instance_health":
            error = validate_arguments(arguments, set())
            return error or tool_result(instance_client().request("/api/health", authenticate=False))
        if name == "bizhub_backup_status":
            error = validate_arguments(arguments, set())
            return error or tool_result(instance_client().request("/backup-status.json", authenticate=False))
        if name == "bizhub_resource_query":
            error = validate_arguments(arguments, {"resource", "limit"}, {"resource"})
            if error:
                return error
            limit = int(arguments.get("limit", 100))
            endpoints = {
                "locations": f"/api/resource/Warehouse?limit_page_length={limit}",
                "sales": f"/api/resource/Sales%20Order?limit_page_length={limit}",
                "procurement": f"/api/resource/Purchase%20Order?limit_page_length={limit}",
                "inventory": f"/api/resource/Stock%20Ledger%20Entry?limit_page_length={limit}",
                "rule_map": "/api/attention/rule-map",
                "bots": "/api/bots/catalog",
                "profile": "/api/auth/me",
            }
            endpoint = endpoints.get(arguments["resource"])
            return tool_result(instance_client().request(endpoint)) if endpoint else error_result("unknown_resource")
        if name == "bizhub_action_preview":
            required = {"action", "data"}
            error = validate_arguments(arguments, required, required)
            if error:
                return error
            if arguments["action"] not in ACTION_NAMES or not isinstance(arguments["data"], dict):
                return error_result("invalid_action_input")
            return tool_result(instance_client().request("/api/business-edits/preview", {"action": arguments["action"], **arguments["data"]}))
        return error_result("unknown_tool", requested_tool=name, allowed_tools=[tool["name"] for tool in TOOLS])
    except (KeyError, TypeError, ValueError) as exc:
        return error_result("operation_failed", detail=str(exc))


def dispatch(message: Any) -> dict[str, Any] | None:
    if not isinstance(message, dict):
        return {"jsonrpc": "2.0", "id": None, "error": {"code": -32600, "message": "Invalid Request"}}
    method = message.get("method")
    request_id = message.get("id")
    if request_id is None:
        return None
    if method == "initialize":
        return {"jsonrpc": "2.0", "id": request_id, "result": {"protocolVersion": PROTOCOL_VERSION, "capabilities": {"tools": {"listChanged": False}}, "serverInfo": SERVER_INFO}}
    if method == "ping":
        result: dict[str, Any] = {}
    elif method == "tools/list":
        result = {"tools": TOOLS}
    elif method == "tools/call":
        result = handle_tool_call(message.get("params") or {})
    else:
        return {"jsonrpc": "2.0", "id": request_id, "error": {"code": -32601, "message": f"Method not found: {method}"}}
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def main() -> int:
    for raw_line in sys.stdin:
        line = raw_line.strip()
        if not line:
            continue
        try:
            response = dispatch(json.loads(line))
        except (TypeError, ValueError) as exc:
            response = {"jsonrpc": "2.0", "id": None, "error": {"code": -32700, "message": f"Invalid JSON-RPC message: {exc}"}}
        if response is not None:
            sys.stdout.write(json.dumps(response, separators=(",", ":")) + "\n")
            sys.stdout.flush()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
