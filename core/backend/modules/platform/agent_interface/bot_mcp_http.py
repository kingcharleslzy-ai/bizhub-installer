"""Stateless Streamable HTTP MCP adapters (public ``/api/bots/mcp`` + loopback-only duty MCP).

三端工具合一与物理分口隔离边界（#4223）：
1. 公网认证接口 ``POST /api/bots/mcp``（经 ``bot_cluster_router`` 挂载、复用正式 ``require_auth``）：
   - 复用已装 ``mcp.server.fastmcp.FastMCP(stateless_http=True, json_response=True)``；
   - 按每次请求的已认证 ``claims`` 动态装配工具面（零跨请求上下文串号）：
     - 普通查单、找报表、看报表结构不在这里：和官方 ``/api/v2/mcp`` 重复，外部 AI 直接走官方口（#4587）；
     - 全员可读（需有效登录＋``alerts.read``）：``trace_document_chain``（按单据逐张核本人权限）；
     - 仅管理员：``readonly_compute``。计算器为什么只给管理员：跑的是调用方直接给的代码，
       自写的语法白名单加资源上限不是系统级隔离，不该当唯一防线直接面对只读号、电视号（#4268 第 3 条）；
       别的账号的外部 AI 自己会算。
     - 写权限账号预演起草（严格拒绝只读/大屏号，仅生成待确认预演载荷，绝不执行静默 ``apply``）：``preview_business_edit_card``、``preview_work_item_action_card``、``preview_threshold_impact``；
   - 物理不注册任何静默落账、改配置或删单工具。
2. 云端值班台内部回环专用 MCP（``LoopbackDutyMcpServer``）：
   - 与公网 ``/api/bots/mcp`` 彻底物理分口，绝不挂进公网 FastAPI/nginx；
   - 仅绑定 ``127.0.0.1`` 随机空闲端口，启用 DNS rebinding 保护、强校验客户端为回环地址且无代理转发头、
     强校验单次运行随机 256-bit Bearer 令牌；
   - 通用任务只领件、留建议、请求核实，不转交账务写入。
"""

from __future__ import annotations

import asyncio
from collections import deque
from collections.abc import Awaitable, Callable, Mapping
import contextlib
import hmac
import json
import logging
import re
import secrets
import socket
import time
from typing import Any

from fastapi import Request
from fastapi.responses import Response
from mcp.server.fastmcp import FastMCP
from mcp.server.transport_security import TransportSecuritySettings

from backend.config import settings

from .bot_cluster_catalog import (
    ERP_READONLY_SQL_TOOL,
    PREVIEW_EDIT_TOOL,
    PREVIEW_THRESHOLD_TOOL,
    PREVIEW_WORK_ITEM_TOOL,
    READONLY_COMPUTE_TOOL,
    TRACE_DOCUMENT_CHAIN_TOOL,
)
from .bot_cluster_team import (
    BotTurnContext,
    _can_use_readonly_sql,
    can_preview_target,
    can_preview_tool,
    _invoke_erp_readonly_sql,
    _invoke_preview_business_edit_card,
    _invoke_preview_work_item_action_card,
    _invoke_readonly_compute,
    _invoke_trace_document_chain,
    _parse_json_arg,
    _reader_for_turn,
)

logger = logging.getLogger(__name__)

PUBLIC_MCP_READONLY_TOOLS: tuple[str, ...] = (
    TRACE_DOCUMENT_CHAIN_TOOL,
    READONLY_COMPUTE_TOOL,
)
PUBLIC_MCP_ADMIN_SQL_TOOL: str = ERP_READONLY_SQL_TOOL
PUBLIC_MCP_PREVIEW_TOOLS: tuple[str, ...] = (
    PREVIEW_EDIT_TOOL,
    PREVIEW_WORK_ITEM_TOOL,
    PREVIEW_THRESHOLD_TOOL,
)
PUBLIC_MCP_ALL_TOOLS: frozenset[str] = frozenset((
    *PUBLIC_MCP_READONLY_TOOLS,
    PUBLIC_MCP_ADMIN_SQL_TOOL,
    *PUBLIC_MCP_PREVIEW_TOOLS,
))

INTERNAL_DUTY_MCP_READ_TOOLS: tuple[str, ...] = (
    "duty_board",
    "platform_query_fact",
    "agent_view_source_images",
    "original_source_read",
    "agent_list_correction_datasets",
    TRACE_DOCUMENT_CHAIN_TOOL,
    READONLY_COMPUTE_TOOL,
)
INTERNAL_DUTY_MCP_LEVEL1_OWNER_TOOLS: tuple[str, ...] = (
    "agent_continue_answered_review",
    "agent_relay_owner_correction",
    "agent_relay_owner_workbench_entry",
)
INTERNAL_DUTY_MCP_TOOLS = frozenset(INTERNAL_DUTY_MCP_READ_TOOLS + INTERNAL_DUTY_MCP_LEVEL1_OWNER_TOOLS)

_LOOPBACK_CLIENT_HOSTS = frozenset({"127.0.0.1", "::1", "::ffff:127.0.0.1"})
_FORBIDDEN_PROXY_HEADERS = frozenset({b"x-forwarded-for", b"x-real-ip", b"forwarded"})
_NON_ADMIN_TRACE_DENIED_DOCTYPES = frozenset({
    "User",
    "Role",
    "Has Role",
    "Employee",
    "Salary Slip",
    "Payroll Entry",
    "System Settings",
    "OAuth Token",
    "OAuth Bearer Token",
    "Access Log",
    "Activity Log",
})
_COMPUTE_RATE_WINDOW_SECONDS = 60.0
_COMPUTE_RATE_MAX_CALLS = 20
_COMPUTE_RATE_HISTORY: dict[str, deque[float]] = {}


def _check_compute_rate_limit(claims: Mapping[str, Any]) -> bool:
    """按登录账号限流公网 ``readonly_compute``（每分钟最多 20 次），防只读/大屏号高频起子进程。"""
    actor = str(claims.get("erpnext_user") or claims.get("jti") or "anonymous").strip() or "anonymous"
    now = time.monotonic()
    cutoff = now - _COMPUTE_RATE_WINDOW_SECONDS
    bucket = _COMPUTE_RATE_HISTORY.setdefault(actor, deque())
    while bucket and bucket[0] < cutoff:
        bucket.popleft()
    if len(bucket) >= _COMPUTE_RATE_MAX_CALLS:
        return False
    bucket.append(now)
    if len(_COMPUTE_RATE_HISTORY) > 512:
        for key in list(_COMPUTE_RATE_HISTORY):
            if not _COMPUTE_RATE_HISTORY[key] or _COMPUTE_RATE_HISTORY[key][-1] < cutoff:
                _COMPUTE_RATE_HISTORY.pop(key, None)
    return True


def _is_admin_writer(claims: Mapping[str, Any]) -> bool:
    return str(claims.get("role") or "").strip().lower() == "admin" and claims.get("read_only") is False


def can_use_write_preview(claims: Mapping[str, Any]) -> bool:
    """严格判定当前已认证账号能否在 ``/api/bots/mcp`` 使用预演起草卡工具（绝不放行只读/大屏号）。"""
    if not isinstance(claims, Mapping):
        return False
    if claims.get("read_only") is not False:
        return False
    if claims.get("dashboard_only") is True:
        return False
    granted = claims.get("permissions")
    if not isinstance(granted, (list, tuple, set, frozenset)):
        return False
    granted_set = {str(item).strip() for item in granted if str(item).strip()}
    if "*" in granted_set:
        return True
    return any(perm.endswith(".write") or perm == "messages.review" for perm in granted_set)


def _denied_json(tool: str, message: str) -> str:
    return json.dumps(
        {
            "status": "error",
            "error_code": "permission_denied",
            "tool": tool,
            "message": message,
        },
        ensure_ascii=False,
    )


def build_public_bot_mcp_server(
    *,
    claims: Mapping[str, Any],
    db: Any,
) -> FastMCP:
    """为单次已认证请求构建角色隔离的无状态 ``FastMCP`` 实例（零跨请求状态共享、零静默写账）。"""
    isolated_claims = dict(claims)
    turn_ctx = BotTurnContext(
        db=db,
        claims=isolated_claims,
    )

    # 公网入口位于 nginx 之后且已由 FastAPI ``require_auth`` 强制鉴权，关闭仅适用于未鉴权本机口的 DNS rebinding 限制。
    mcp = FastMCP(
        name="bizhub-bots",
        instructions="BizHub BOS 通用深查与预演确认卡 MCP（只读查账＋安全壳预演，绝不静默写账）。",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/",
        transport_security=TransportSecuritySettings(enable_dns_rebinding_protection=False),
    )

    @mcp.tool(name=TRACE_DOCUMENT_CHAIN_TOOL)
    async def trace_document_chain(doctype: str, name: str, max_depth: int = 2) -> str:
        """只读：追踪任意 ERPNext 单据的上下游单据链、附件与时间线摘要（max_depth 限 1~2）。"""
        clean_dt = str(doctype or "").strip()
        if clean_dt in _NON_ADMIN_TRACE_DENIED_DOCTYPES and not _is_admin_writer(isolated_claims):
            return _denied_json(TRACE_DOCUMENT_CHAIN_TOOL, "单据串查仅限本人授权的业务单据。")
        from backend.routers.auth import permits_target
        if not await permits_target(isolated_claims, clean_dt, name, "read"):
            return _denied_json(TRACE_DOCUMENT_CHAIN_TOOL, f"当前账号无权穿链读取单据：{clean_dt}")
        return await _invoke_trace_document_chain(
            turn_ctx,
            doctype=clean_dt,
            name=name,
            max_depth=max_depth,
        )

    if _is_admin_writer(isolated_claims):
        @mcp.tool(name=READONLY_COMPUTE_TOOL)
        async def readonly_compute(code: str, data_json: str = "") -> str:
            """隔离只读精确计算器：对传入 JSON 数据做求和、差额、均值、占比或分组汇总（无状态单次调用）。"""
            if not _check_compute_rate_limit(isolated_claims):
                return json.dumps(
                    {
                        "status": "error",
                        "error_code": "rate_limited",
                        "tool": READONLY_COMPUTE_TOOL,
                        "message": "计算器调用过于频繁，请稍后重试。",
                    },
                    ensure_ascii=False,
                )
            return await _invoke_readonly_compute(
                turn_ctx,
                code=code,
                input_result_indexes_json="[]",
                data_json=data_json,
            )

    if _can_use_readonly_sql(turn_ctx):
        @mcp.tool(name=PUBLIC_MCP_ADMIN_SQL_TOOL)
        async def erp_readonly_sql(sql: str) -> str:
            """只读（仅老板/管理员本人）：对站点业务主表与明细子表执行受控单条 SELECT 查询（5 秒超时、最多 200 行）。"""
            return await _invoke_erp_readonly_sql(turn_ctx, sql)

    if can_preview_tool(isolated_claims, PREVIEW_EDIT_TOOL):
        @mcp.tool(name=PREVIEW_EDIT_TOOL)
        async def preview_business_edit_card(
            dataset_key: str,
            row_key: str,
            patch_json: str,
            create: bool = False,
            advice: str = "",
        ) -> str:
            """受控改账与新建预演：走安全壳保存点真预演并生成待确认卡片（绝不静默落账）。
            advice：一句话写你建议批不批、为什么（120 字内，只显示在卡上给本人看，不影响执行）。"""
            if not can_use_write_preview(isolated_claims):
                return _denied_json(PREVIEW_EDIT_TOOL, "只读或无写权限账号禁止调用改账预演工具。")
            try:
                patch = _parse_json_arg(patch_json, expected_type=dict, field_name="patch_json")
            except (ValueError, json.JSONDecodeError) as exc:
                return json.dumps(
                    {"status": "rejected", "reason": "invalid_patch_json", "hint": str(exc)},
                    ensure_ascii=False,
                )
            payload = await _invoke_preview_business_edit_card(
                turn_ctx,
                dataset_key=dataset_key,
                row_key=row_key,
                patch=patch,
                owner_quote="",
                create=create,
                advice=advice,
            )
            return json.dumps(payload, ensure_ascii=False, default=str)

    if can_preview_tool(isolated_claims, PREVIEW_WORK_ITEM_TOOL):
        @mcp.tool(name=PREVIEW_WORK_ITEM_TOOL)
        async def preview_work_item_action_card(
            item_key: str,
            action_id: str,
            note: str = "",
            advice: str = "",
        ) -> str:
            """待办/关注处理预演：生成待确认处理卡片，绝不静默提交。
            advice：一句话写你建议批不批、为什么（120 字内，只显示在卡上给本人看，不影响执行）。"""
            if not can_use_write_preview(isolated_claims):
                return _denied_json(PREVIEW_WORK_ITEM_TOOL, "只读或无写权限账号禁止调用待办预演工具。")
            payload = await _invoke_preview_work_item_action_card(
                turn_ctx,
                item_key=item_key,
                action_id=action_id,
                owner_quote="",
                note=note,
                advice=advice,
            )
            return json.dumps(payload, ensure_ascii=False, default=str)

    if can_preview_tool(isolated_claims, PREVIEW_THRESHOLD_TOOL):
        @mcp.tool(name=PREVIEW_THRESHOLD_TOOL)
        async def preview_threshold_impact(
            threshold_key: str,
            new_value: float,
            module_id: str = "",
        ) -> str:
            """只读：调业务阈值前的有界历史影响预演（绝不写库）。"""
            if not await can_preview_target(turn_ctx, PREVIEW_THRESHOLD_TOOL, "System Settings", "System Settings", "write"):
                return _denied_json(PREVIEW_THRESHOLD_TOOL, "只读或无写权限账号禁止调用阈值预演工具。")
            fn = turn_ctx.preview_threshold_impact_fn
            if fn is None:
                from backend.modules.platform.operations.public import (
                    preview_threshold_impact as _preview_threshold_impact,
                )

                fn = _preview_threshold_impact
            payload = await fn(
                threshold_key,
                new_value,
                module_id=module_id,
                erp_read_fn=_reader_for_turn(turn_ctx),
            )
            return json.dumps(payload, ensure_ascii=False, default=str)

    _register_workbuddy_tools(mcp, isolated_claims)
    return mcp


# WorkBuddy 等外部助手的配置三件（三方合议 4.4）：只读诊断连接、看本人有权的生效摘要、起草结构化配置差异并给站内试读链接。
# 插件不能确认、改规则、换钥匙、触发无预算重读或提交账务：这里没有任何写口，采用只能管理员本人在站内点。
WORKBUDDY_TOOLS: tuple[str, ...] = ("workbuddy_diagnose", "company_settings_summary", "draft_company_settings_change")


def _is_owner_session(claims: Mapping[str, Any]) -> bool:
    return claims.get("role") == "admin" and claims.get("read_only") is False and not claims.get("dashboard_only")


def _register_workbuddy_tools(mcp: FastMCP, claims: Mapping[str, Any]) -> None:
    granted = {str(item) for item in claims.get("permissions") or ()}

    @mcp.tool(name="workbuddy_diagnose")
    async def workbuddy_diagnose() -> str:
        """只读：连接诊断——连上了哪个站、以谁的身份、能读能写哪些面、能用哪几个工具（不含任何钥匙）。"""
        return json.dumps({
            "status": "ok", "site": settings.public_site_url or None, "company": settings.erpnext_company or None,
            "user": claims.get("erpnext_user"), "role": claims.get("role"),
            "read_only": claims.get("read_only") is not False, "permissions": sorted(granted),
            "can_draft_settings": _is_owner_session(claims),
            "note": "插件只能读和起草；确认、改规则、换钥匙、付费重读、提交账务都要本人在站内办。",
        }, ensure_ascii=False)

    @mcp.tool(name="company_settings_summary")
    async def company_settings_summary() -> str:
        """只读：本公司生效配置摘要（启用功能、岗位名称和工具数、渠道绑定数、默认值），不含工作说明正文。"""
        if not granted & {"*", "alerts.read", "operations.read"}:
            return _denied_json("company_settings_summary", "当前账号无权查看本公司配置。")
        from backend.modules.platform.operations.public import read_company_settings, company_settings_summary_of

        current = await read_company_settings()
        return json.dumps({"status": "ok", "digest": current["digest"], "summary": company_settings_summary_of(current["config"])},
                          ensure_ascii=False, default=str)

    @mcp.tool(name="draft_company_settings_change")
    async def draft_company_settings_change(changes_json: str, expected_digest: str) -> str:
        """起草：把要改的几栏（JSON，顶层栏整栏替换）合进当前配置，校验后返回逐栏差异和站内试读链接；不保存、不确认。

        管理员打开链接看差异、跑同类旧单试读，再本人点采用。"""
        if not _is_owner_session(claims):
            return _denied_json("draft_company_settings_change", "只有管理员本人登录能起草本公司配置。")
        try:
            changes = _parse_json_arg(changes_json, expected_type=dict, field_name="changes_json")
        except (ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"status": "rejected", "reason": "invalid_changes_json", "hint": str(exc)}, ensure_ascii=False)
        from backend.modules.platform.operations.public import draft_company_settings

        payload = await draft_company_settings(changes, expected_digest=str(expected_digest or ""), claims=claims)
        return json.dumps(payload, ensure_ascii=False, default=str)


async def _dispatch_fastmcp_stateless_http(mcp: FastMCP, request: Request) -> Response:
    """将单次 FastAPI HTTP 请求桥接到无状态 ``FastMCP.session_manager`` 并返回完整 HTTP 响应。"""
    body = await request.body()
    # 兼容仅带 application/json 或 */* 的轻量客户端（json_response=True 模式仅需 application/json）。
    raw_headers = list(request.scope.get("headers") or ())
    has_accept = any(name.lower() == b"accept" for name, _val in raw_headers)
    if not has_accept:
        raw_headers.append((b"accept", b"application/json, text/event-stream"))
    else:
        normalized_headers: list[tuple[bytes, bytes]] = []
        for name, val in raw_headers:
            if name.lower() == b"accept" and b"application/json" not in val.lower() and b"*/*" in val:
                normalized_headers.append((name, b"application/json, text/event-stream"))
            else:
                normalized_headers.append((name, val))
        raw_headers = normalized_headers

    inner_scope = {
        **request.scope,
        "path": "/",
        "raw_path": b"/",
        "root_path": "",
        "headers": raw_headers,
    }
    sent_body = False

    async def receive() -> dict[str, Any]:
        nonlocal sent_body
        if not sent_body:
            sent_body = True
            return {"type": "http.request", "body": body, "more_body": False}
        return {"type": "http.disconnect"}

    status_code = 500
    response_headers: list[tuple[bytes, bytes]] = []
    chunks: list[bytes] = []

    async def send(message: dict[str, Any]) -> None:
        nonlocal status_code, response_headers
        msg_type = message.get("type")
        if msg_type == "http.response.start":
            status_code = int(message.get("status", 200))
            response_headers = list(message.get("headers") or ())
        elif msg_type == "http.response.body":
            chunk = message.get("body") or b""
            if chunk:
                chunks.append(bytes(chunk))

    # 触发 lazy session_manager 创建
    mcp.streamable_http_app()
    async with mcp.session_manager.run():
        await mcp.session_manager.handle_request(inner_scope, receive, send)

    resp = Response(content=b"".join(chunks), status_code=status_code)
    for k, v in response_headers:
        key = k.decode("latin-1")
        if key.lower() == "content-length":
            continue
        resp.headers.append(key, v.decode("latin-1"))
    resp.headers["Cache-Control"] = "no-store"
    return resp


async def handle_public_bot_mcp_request(
    request: Request,
    *,
    claims: Mapping[str, Any],
    db: Any,
) -> Response:
    """处理公网认证 ``POST /api/bots/mcp`` 请求（无状态 JSON-RPC Streamable HTTP）。"""
    mcp = build_public_bot_mcp_server(claims=claims, db=db)
    return await _dispatch_fastmcp_stateless_http(mcp, request)


# ---------------------------------------------------------------------------
# 云端值班台一级受控工具（Agno API 轨进程内直调 & ACP CLI 轨回环专用 MCP 100% 同源）
# ---------------------------------------------------------------------------

def _default_session_factory() -> Any:
    from backend.database import async_session

    return async_session


# ERPNext 自带的往来方栏（客户、供应商、收付款单的往来方）：往来方名是中文、不带数字，按栏名认。
_CORRECTION_PARTY_FIELDS = ("customer", "supplier", "party", "party_name")
# 单号、批号、明细行号这类“指向某张单”的值按样子认，不再按栏名列名单（#4590）：
# 原来的手写名单（invoice_name、batch_no……）漏了生产轮次的 production_run，又认不出“父单/子行”行号，
# 值班台凭所有者答复补提炉、撤误化料一律被判“和本件对不上”（#4589）。
# 认法：只有可见英文字符（不含空白、汉字）、同时有数字和非数字、不是纯日期时间数字，或 8 位以上纯数字（发票号码）；
# 日期、金额、仓库名、公司名、科目名、中文备注都不算。
_DOC_REF_SHAPE = re.compile(r"^(?:(?=.*\d)(?=.*[^\d:./-])[\x21-\x7e]{4,140}|\d{8,30})$")
# 单号要在证据里整段出现：前后不能紧挨着单号里会用的字符，免得货品编码因为是批号的前半截就被认成本件的。
_REF_CHARS = r"A-Za-z0-9_\-:@/."


def _ref_in(ref: str, haystack: str) -> bool:
    # “单据类型:单号”是本系统自己引用正式单的写法：读单核到的正式单、通用更正的行号
    # 都这么写，冒号后整段也算出现。原来冒号算单号字符，读单结果里写明的目标单反被判“没出现”，按它补明细行一律被拦（#4606）。
    return bool(re.search(rf"(?:(?<![{_REF_CHARS}])|(?<=[A-Za-z ]:)){re.escape(ref)}(?![{_REF_CHARS}])", haystack))


def _resolve_correction_dataset_spec(specs: Mapping[str, Any], dataset_key: str) -> Any | None:
    """按数据集键或底层表名解析已登记的更正数据集（复用 DatasetSpec 真属性，避免手写名单）。"""
    wanted = str(dataset_key or "").strip()
    if not wanted:
        return None
    if wanted in specs:
        return specs[wanted]
    for spec in specs.values():
        table = getattr(getattr(spec, "rows", None), "table", None)
        if table and str(table) == wanted:
            return spec
    return None


def _format_correction_dataset_row(spec: Any) -> dict[str, Any]:
    """从 DatasetSpec 真实属性输出值班台可见的更正数据集定义（与 bizhub_mcp_service 同源口径）。"""
    allowed_fields = frozenset(getattr(spec, "allowed_fields", ()) or ())
    raw_create_fields = frozenset(getattr(spec, "create_fields", ()) or ())
    owner_create = getattr(spec, "owner_create", None)
    create_fields = (raw_create_fields or allowed_fields) if owner_create is not None else frozenset()
    required_fields = frozenset(getattr(spec, "required_fields", ()) or ())
    create_required_fields = frozenset(getattr(spec, "create_required_fields", ()) or ())
    field_labels = getattr(spec, "field_labels_zh", None) or {}
    field_kinds = getattr(spec, "field_kinds", None) or {}
    field_exceptions = getattr(spec, "field_exceptions", None) or {}
    key = str(getattr(spec, "key", "") or "")
    row_prefix = str(getattr(spec, "row_prefix", "") or "")
    return {
        "dataset_key": key,
        "label_zh": str(getattr(spec, "label_zh", "") or key),
        "row_key": f"{row_prefix}:<row id>" if row_prefix else "<row id>",
        "editable_fields": sorted(allowed_fields),
        "create_fields": sorted(create_fields),
        "fields": [
            {
                "field": name,
                "label_zh": field_labels.get(name, ""),
                "kind": field_kinds.get(name, "text"),
                "required": name in required_fields,
                "for_create": name in create_fields,
                "required_for_create": name in create_fields and (
                    name in required_fields or name in create_required_fields
                ),
                **({"cannot_change": field_exceptions[name]} if name in field_exceptions else {}),
            }
            for name in sorted(allowed_fields | raw_create_fields | set(field_exceptions))
        ],
        "supports_edit": getattr(spec, "owner_edit", None) is not None,
        "supports_create": bool(create_fields),
        "supports_void": getattr(spec, "owner_void", None) is not None,
        "supports_replace": getattr(spec, "owner_replace", None) is not None,
        "replace_fields": dict(getattr(spec, "replace_fields", None) or {}),
        "effect": str(getattr(spec, "risk_label", "") or ""),
        "hint": str(getattr(spec, "agent_hint", "") or ""),
    }


def _row_scope_anchors(row: Mapping[str, Any], *, parent_field: str = "") -> tuple[list[str], list[str]]:
    """从负责方只读投影行或新建补丁里取往来方与关联单号锚点，用于核验目标单据与当前领办案件的关联性。

    往来方按 ERPNext 自带栏名取；关联单号按值的样子取（见 ``_DOC_REF_SHAPE``），表头、明细都看；
    数据集登记了父单栏（如生产轮次阶段行的 ``production_run``）的，父单号不论样子都算锚点。
    单据现挂的附件清单（通用单据投影里的 ``files``）不算锚点（#4599）：文件名不是业务关联，按它认会让挂着同名
    原件的别家单据（如别的炉次批次上也叫“203.jpg”的照片）因为证据里写了“203.jpg”就被当成本件的单。
    """
    parties: list[str] = []
    docs: list[str] = []
    if parent_field and (parent := str(row.get(parent_field) or "").strip()):
        docs.append(parent)
    row = {key: value for key, value in row.items() if key != "files"}

    def walk(value: Any, key: str, depth: int) -> None:
        if isinstance(value, Mapping):
            if depth < 4:
                for sub_key, sub_value in value.items():
                    walk(sub_value, str(sub_key), depth + 1)
        elif isinstance(value, (list, tuple)):
            if depth < 4:
                for item in value:
                    walk(item, key, depth + 1)
        elif isinstance(value, str):
            text = value.strip()
            if key in _CORRECTION_PARTY_FIELDS and len(text) >= 2:
                parties.append(text)
            elif _DOC_REF_SHAPE.match(text):
                docs.append(text)

    walk(row, "", 0)
    return parties, docs


def _anchored(haystack: str, parties: list[str], docs: list[str]) -> bool:
    """往来方名照原样在证据里找；单号要整段出现。"""
    return any(party in haystack for party in parties) or any(_ref_in(doc, haystack) for doc in docs)


def _json_value(value: Any) -> Any:
    if isinstance(value, str) and value.strip()[:1] in {"[", "{"}:
        try:
            return json.loads(value)
        except ValueError:
            return None
    return value


def _referenced_documents(patch: Mapping[str, Any]) -> list[str]:
    """通用更正新建里点名要动或要借的现成单据（“单据类型:单号”）：从哪张来源单生成、对冲双方、拆哪个批次。
    ``$序号`` 指同一请求前面某步办出的单，那一步自己核过，不再核。"""
    source, offset, split = (_json_value(patch.get(key)) for key in ("from", "offset", "split_batch"))
    refs = []
    if isinstance(source, Mapping) and not str(source.get("name") or "").startswith("$"):
        refs.append(f"{source.get('doctype') or ''}:{source.get('name') or ''}")
    if isinstance(offset, Mapping):
        refs += [str(offset.get("voucher") or ""), str(offset.get("invoice") or "")]
    if isinstance(split, Mapping):
        refs.append(f"Batch:{split.get('batch') or ''}")
    return refs


def _own_record_keys(event: Mapping[str, Any], task_key: str) -> tuple[set[str], set[str], set[str]]:
    """本件自己的待办（按待办编号、待办单号）和来源消息、邮件（按往来记录的来源键）。

    为什么要单认（#4599）：原件常挂在这两处——办公同步、所有者答复的图挂在待办上，群消息、邮件的原件挂在
    来源那条往来记录（Communication）上。它们不是业务单据，投影里没有往来方和单号，按“挂的单和本件对得上”
    永远认不出：群消息、邮件待审的原件一律被判对不上，所有者待办上的图也一样。编号都取自领办事件快照，不另查。
    """
    from backend.modules.platform.source_ingress.public import mail_store, message_store

    todos = {task_key, str(event.get("todo_key") or "")}
    # 待办单号：通用站按原生待办单号领件（任务号就是单号），原生事件的 source_ref 写“ToDo:单号”。
    source_ref = str(event.get("source_ref") or "")
    todo_names = {task_key, source_ref.partition(":")[2] if source_ref.startswith("ToDo:") else ""}
    sources: set[str] = set()
    for member in (event, *(item for item in event.get("members") or () if isinstance(item, Mapping))):
        todos.update(str(key or "") for key in (*(member.get("owner_todo_keys") or ()), *(member.get("round_todo_keys") or ())))
        kind = str(member.get("event_kind") or "")
        store = message_store if kind.startswith("wechat") else mail_store if kind.startswith("mail") else None
        for number in (member.get("source_id"), *(member.get("batch") or ())):
            if store is not None and str(number or "").strip().isdecimal():
                sources.add(store.source_key(int(str(number).strip())))
    return todos - {""}, todo_names - {""}, sources


async def _file_owner_in_scope(session: Any, url: str, *, task_key: str = "", **scope: Any) -> bool:
    """站上已有的这份文件现挂在哪张单上：挂在本件自己的待办、来源消息或邮件上，或挂的单和本件对得上，就算本件的文件。
    只凭文件名不认：同名原件（如各炉次的“203.jpg”）挂在别的单上，凭名字放行就是把别家的原件挂过来。"""
    from backend.modules.platform.operations.public import ErpClient

    todos, todo_names, sources = _own_record_keys(scope["event"], task_key)
    erp = ErpClient.from_settings()
    try:
        owners = await erp.list("File", fields=["attached_to_doctype", "attached_to_name"],
                                filters=[["file_url", "=", url], ["attached_to_name", "is", "set"]], live=True)
        if any(row.get("attached_to_doctype") == "ToDo" and str(row["attached_to_name"]) in todo_names for row in owners):
            return True
        for doctype, field, own in (("ToDo", "bizhub_todo_key", todos), ("Communication", "bizhub_source_key", sources)):
            names = [str(row["attached_to_name"]) for row in owners if row.get("attached_to_doctype") == doctype]
            if names and own and await erp.list(doctype, fields=["name"], live=True,
                                                filters=[["name", "in", names], [field, "in", sorted(own)]]):
                return True
    finally:
        await erp.close()
    for owner in owners:
        try:
            await _require_correction_target_in_scope(
                session, row_key=f"{owner['attached_to_doctype']}:{owner['attached_to_name']}", **scope)
            return True
        except _RelayRefused:
            continue
    return False


def _missing_parties(patch: Mapping[str, Any] | None, haystack: str) -> list[str]:
    """新建补丁表头里写了、证据里又没原样出现的往来方。"""
    fields = _json_value((patch or {}).get("fields"))
    return [party for party in _row_scope_anchors(fields if isinstance(fields, Mapping) else {})[0] if party not in haystack]


async def _row_parties(session: Any, spec: Any, ref: str) -> list[str]:
    """一张现成单据表头的往来方（按数据集读单投影取，明细行里别家的不算）；读不到、还没办出来（``$序号``）的算没有。"""
    from backend.modules.platform.evidence.public import BusinessEditError

    if not ref or ":$" in ref or ref.startswith("$") or not callable(getattr(spec, "rows", None)):
        return []
    try:
        row = await spec.rows(session, ref)
    except BusinessEditError:
        return []
    header = row.get("fields") if isinstance(row, Mapping) else None
    return _row_scope_anchors(header)[0] if isinstance(header, Mapping) else []


async def _link_correction_to_sources(
    spec: Any, row_key: str, result: Mapping[str, Any], *, patch: Mapping[str, Any], event: Mapping[str, Any],
    evidence_ids: list[int], task_key: str, create: bool,
) -> dict[str, Any]:
    """凭本件群消息通用更正写成的单，挂回那条消息（消息口唯一挂单口 ``link_documents``，已挂着的不动）。

    为什么（#4606）：待审续办被校验卡住时，值班台改走统一更正把账写进原生单，再按“已入账”结掉待审。读单写账、
    生产单据补行都会把单挂回来源消息，通用更正却不挂：整条消息只有这一笔时，结掉待审后消息没挂单，被判成“不用记”。
    只挂本件自己的来源消息（同群别的消息只是核对用的，不挂）；作废不算入账，不挂。
    """
    if str(getattr(spec, "key", "") or "") != "erpnext.document":
        return {}  # 专门数据集按各自负责方挂（如生产轮次补阶段按“依据消息号”挂回）
    if set(patch) & {"steps", "offset", "split_batch", "rename_to", "merge_into"}:
        return {}  # 几步一次办、对冲、拆批、改名合并不是“一张单记下这笔”，回的单号也不一定是入账那张，不挂
    from backend.modules.platform.source_ingress.public import message_store

    _todos, _todo_names, sources = _own_record_keys(event, task_key)
    numbers = [number for number in evidence_ids if message_store.source_key(number) in sources]
    if not numbers:
        return {}
    ref = str((result.get("row_key") if create else row_key) or "")
    ref = ref.removeprefix("erpnext.document:")
    try:
        if not create:
            ref, _values = await spec.resolve_refs(None, ref, {})  # 作废＋修订过的认到现单
        doctype, _sep, name = ref.partition(":")
        if not doctype or not name or name.startswith("$"):
            return {}
        await message_store.link_documents([(doctype, name, numbers)])
    except Exception as exc:  # noqa: BLE001 - 单已写成，挂不上照实报给值班台
        logger.warning("correction source link failed: %s", exc)
        return {"linked": False, "message_ids": numbers,
                "message": f"单已写成，挂回来源消息没成功：{exc}；不要重写这张单，按程序故障交开发。"}
    return {"linked": True, "document": f"{doctype}:{name}", "message_ids": numbers}


class _RelayRefused(Exception):
    """值班台三个转办入口的拒绝：带分类码和一句说清原因的话。

    为什么分开说（#4555）：原来参数写错、租约失效、依据不成立、目标单和本件对不上，全回同一句
    “本次领件或答复无法核实”，值班台分不出是自己能改的、该问所有者的还是程序坏了，同一句话交了四次开发
    （#4441、#4513、#4555 两轮），开发也查不出当时卡在哪一步。程序或 ERPNext 真出错的不走这里，照旧报
    ``duty_board_unavailable``。
    """

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _refused_json(tool: str, exc: _RelayRefused) -> str:
    return json.dumps(
        {"status": "error", "error_code": exc.code, "tool": tool, "message": exc.message},
        ensure_ascii=False,
    )


def _relay_json_arg(raw: str, field_name: str) -> dict[str, Any]:
    try:
        return _parse_json_arg(raw, expected_type=dict, field_name=field_name)
    except ValueError as exc:  # json.JSONDecodeError 也是 ValueError
        raise _RelayRefused("invalid_arguments", f"{field_name} 要写成 JSON 对象：{exc}") from exc


async def _claimed_basis(session: Any, task_id: str, claim_token: str, answer_id: str, **kwargs: Any) -> Any:
    """经值班任务板共用入口核验租约和依据；租约失效和依据不成立分开报，原因照任务板的原话。"""
    from backend.modules.platform.message_operations.public import claimed_owner_reply

    try:
        return await claimed_owner_reply(session, task_id, claim_token, answer_id, **kwargs)
    except ValueError as exc:
        raise _RelayRefused("claim_invalid", str(exc) or "这件任务不在你手上了，请重新领") from exc
    except PermissionError as exc:
        raise _RelayRefused("answer_basis_invalid", str(exc) or "本人答复或来源证据核不上") from exc


_SYSTEM_DOCTYPE_DENIED = "账号、权限、设置这类系统单据不在值班更正范围，要改先问所有者。"
_BAD_ROW_KEY = "row_key 写法不对：通用更正填“单据类型:单号”，专门数据集按 agent_list_correction_datasets 给的行号格式填。"
_TARGET_OUT_OF_SCOPE = (
    "要改的单和这件领办任务对不上：本件的待办说明、读单结果、来源消息原文和所有者答复里，"
    "都没出现这张单的单号、它的往来方或它挂的单。这不是程序故障，不用交开发；"
    "确是本件要改的，先问所有者（问题里写清是哪家往来方的哪笔业务），他回话后再办。"
)


async def _require_correction_target_in_scope(
    session: Any,
    *,
    event: Mapping[str, Any],
    spec: Any,
    row_key: str,
    evidence_texts: tuple[str, ...],
    create: bool = False,
    patch: Mapping[str, Any] | None = None,
    owner_reply: str = "",
    task_key: str = "",
    source_parties: frozenset[str] = frozenset(),
) -> None:
    """核验新建或更正的单据属于当前已领办的任务范围，不属于就带原因拒绝。

    ``task_key`` 是领办的任务号（值班台自己那张待办的编号），认挂在本件待办上的原件用；``source_parties`` 是同一次
    几步一次办里各步原单和各步点名来源单的表头往来方，从前面某步办出的单（``$序号``）生成时照它原样写往来方认它（#4599）。

    为什么要核（#4441）：值班台一次只办领到的这一件，不能凭这件的租约去动别家、别的事的单。
    允许四类可验证绑定（按从强到弱顺序）：
    1. 事件直接指向该数据集与行号（object_id + scope）；
    2. 原生待办/事件引用直接指向该单号（reference_name / todo_key / round_todo_keys）；
    3. 目标单号直接出现在本次任务的受信任证据中（待办说明、待审读单结果、来源消息原文，凭所有者答复时另加
       本人答复、问句、答复前备注）；
    4. 目标单据的只读投影（往来方或已挂关联单据号）直接命中本次任务的受信任证据（如客户对账表待审涉及该客户已有收款单撤挂）。
    明细行数据集的行号“父单/子行”拆开比，数据集登记的父单栏也算锚点（#4590：原来按手写栏名单取锚点，
    漏了生产轮次，所有者答复过的补提炉、撤误化料也被判对不上）。
    """
    spec_key = str(getattr(spec, "key", "") or "")
    if getattr(spec, "owner_create" if create else "owner_edit", None) is None:
        raise _RelayRefused(
            "dataset_not_supported",
            f"数据集 {spec_key} 不支持{'新建' if create else '修改'}；用 agent_list_correction_datasets 查清单，"
            "专门数据集办不了的改用通用更正 erpnext.document。",
        )
    haystack = "\n".join(part for part in evidence_texts if part)
    # 数据集登记的父单栏（明细行数据集才有，如生产轮次阶段行的 production_run）。
    parent_field = str(getattr(getattr(spec, "rows", None), "parent_field", None) or "")
    if create:
        if not patch:
            raise _RelayRefused("invalid_arguments", "新建要在 patch_json 里写新单的字段。")
        if spec_key == "erpnext.document" and (patch.get("steps") or patch.get("from") or _referenced_documents(patch)):
            # 几步一次办：每一步照单步一样核（改的单、新建的单各自要和本件对得上）；从来源单生成、对冲、拆批：
            # 来源单、冲账双方、原批次都要是本件的事（#4596）。表头里另写的往来方也得在证据里，不能借来源单生成到别家。
            steps = _json_value(patch.get("steps")) or []
            steps = [step if isinstance(step, Mapping) else {} for step in steps] if isinstance(steps, list) else []
            patches = [_json_value(step.get("patch")) for step in steps]
            patches = [step_patch if isinstance(step_patch, Mapping) else None for step_patch in patches]
            batch_parties = set(source_parties)
            if any(not step.get("row_key") and _missing_parties(step_patch, haystack) for step, step_patch in zip(steps, patches)):
                for ref in {str(step.get("row_key") or "") for step in steps} | {
                        ref for step_patch in patches if step_patch for ref in _referenced_documents(step_patch)}:
                    batch_parties.update(await _row_parties(session, spec, ref))
            for step, step_patch in zip(steps, patches):
                await _require_correction_target_in_scope(
                    session, event=event, spec=spec, row_key=str(step.get("row_key") or ""),
                    evidence_texts=evidence_texts, create=not step.get("row_key"), patch=step_patch,
                    owner_reply=owner_reply, task_key=task_key, source_parties=frozenset(batch_parties))
            refs = _referenced_documents(patch)
            for ref in refs:
                await _require_correction_target_in_scope(
                    session, event=event, spec=spec, row_key=ref, evidence_texts=evidence_texts, owner_reply=owner_reply,
                    task_key=task_key)
            if parties := [party for party in _missing_parties(patch, haystack) if party not in source_parties]:
                # 表头照来源单原样写往来方全称（证据里常只写简称），和已核过的来源单、对冲双方或同批各步原单
                # 任一张的表头往来方相同就放行；换成既不是这些单的、也没在证据里出现的另一家，照旧拦（#4599）。
                known: set[str] = set()
                for ref in refs:
                    known.update(await _row_parties(session, spec, ref))
                if any(party not in known for party in parties):
                    raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
            return
        if spec_key == "erpnext.document":
            doctype = str(patch.get("doctype") or "").strip()
            if not doctype:
                raise _RelayRefused("invalid_arguments", "通用更正新建要在 patch_json 里写 doctype（单据类型）。")
            if doctype in _NON_ADMIN_TRACE_DENIED_DOCTYPES:
                raise _RelayRefused("target_out_of_scope", _SYSTEM_DOCTYPE_DENIED)
        # 新建尚无单号，按往来方、父单或挂接单核对；都对不上时只认本人答复且任务已指定目标。
        parties, docs = _row_scope_anchors(patch, parent_field=parent_field)
        if parties or docs:
            if _anchored(haystack, parties, docs):
                return
            raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)
        if owner_reply and event.get("scope") == spec_key and (
            spec_key != "erpnext.document" or event.get("reference_type") == doctype
        ):
            return
        raise _RelayRefused(
            "target_out_of_scope",
            "新建的内容里没有往来方或关联单号可以和本件核对；补上往来方或关联单号，或先问所有者、凭他的答复办。",
        )
    row_prefix = str(getattr(spec, "row_prefix", "") or "")
    clean_row_key = str(row_key or "").strip()
    prefix = f"{row_prefix}:" if row_prefix else ""
    reader_ref_text = clean_row_key[len(prefix):].strip() if prefix and clean_row_key.startswith(prefix) else clean_row_key
    if not reader_ref_text:
        raise _RelayRefused("invalid_arguments", _BAD_ROW_KEY)
    if spec_key == "erpnext.document":
        doctype, _, doc_name = reader_ref_text.partition(":")
        doctype = doctype.strip()
        doc_name = doc_name.strip()
        if not doctype or not doc_name:
            raise _RelayRefused("invalid_arguments", _BAD_ROW_KEY)
        if doctype in _NON_ADMIN_TRACE_DENIED_DOCTYPES:
            raise _RelayRefused("target_out_of_scope", _SYSTEM_DOCTYPE_DENIED)
    else:
        doc_name = reader_ref_text

    # 合并：保留的那一张也得是本件的事，不能把本件的单并进一家不相干的（往来方名照原样找、单号整段找）。
    merge_into = str((patch or {}).get("merge_into") or "").strip()
    if merge_into and not (merge_into in haystack or _ref_in(merge_into, haystack)):
        raise _RelayRefused("target_out_of_scope", "要并入的那一张在本件的待办说明、所有者答复和来源里都没出现；先问所有者并入哪一家。")
    # 挂附件：挂的那份文件也得是本件的事（地址在证据里，或它现挂的单和本件对得上），不能把别家的私有文件挂过来（#4596）。
    files = _json_value((patch or {}).get("files"))
    for item in files if spec_key == "erpnext.document" and isinstance(files, list) else ():
        url = str(item.get("file_url") or "") if isinstance(item, Mapping) and not item.get("_delete") else ""
        if url and url not in haystack and not await _file_owner_in_scope(
                session, url, task_key=task_key, event=event, spec=spec, evidence_texts=evidence_texts,
                owner_reply=owner_reply):
            raise _RelayRefused("target_out_of_scope", f"要挂的文件 {url} 和本件对不上；先问所有者这份文件该挂到哪张单。")
    if clean_row_key == str(event.get("object_id") or "") and spec_key == str(event.get("scope") or ""):
        return
    ref_name = str(event.get("reference_name") or "").strip()
    if ref_name and doc_name == ref_name:
        return
    if len(doc_name) >= 4:
        todo_keys = [str(event.get("todo_key") or ""), *(str(k or "") for k in (event.get("round_todo_keys") or ()))]
        if any(doc_name in tk for tk in todo_keys if tk):
            return
        if doc_name in haystack:
            return
    # 登记了父单栏的明细行数据集，行号是“父单/子行”：任意一段整段出现在本件证据里即可（如生产轮次/阶段行，#4589）。
    if parent_field and any(_ref_in(part.strip(), haystack) for part in doc_name.split("/") if len(part.strip()) >= 4):
        return

    rows_reader = getattr(spec, "rows", None)
    row = None
    if haystack and callable(rows_reader):
        reader_ref: Any = reader_ref_text
        if not getattr(spec, "ref_rows", False):
            try:
                reader_ref = int(reader_ref_text)
            except ValueError:
                reader_ref = None
        if reader_ref is not None:
            from backend.modules.platform.evidence.public import BusinessEditError

            try:
                row = await rows_reader(session, reader_ref)
            except BusinessEditError as exc:  # 负责方说这行读不了（不存在、不在更正范围）：照它的原话报
                raise _RelayRefused("invalid_arguments", f"按 row_key 读不到要改的单：{exc}") from exc
    if isinstance(row, Mapping):
        parties, docs = _row_scope_anchors(row, parent_field=parent_field)
        if _anchored(haystack, parties, docs):
            return
    raise _RelayRefused("target_out_of_scope", _TARGET_OUT_OF_SCOPE)


def _build_duty_desk_handlers(
    *,
    native_images: bool = False,
    session_factory: Any | None = None,
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> dict[str, Callable[..., Awaitable[Any]]]:
    """构造云端值班台唯一受控一级工具集（仅只读深查＋既有 Owner 入口，严禁 shell/改代码/裸写库）。"""
    sf = session_factory or _default_session_factory()
    internal_claims = {"auth_source": "internal_duty_desk", "read_only": True, "permissions": []}

    async def duty_board(
        action: str,
        preview: bool = False,
        task_id: str = "",
        claim_token: str = "",
        note: str = "",
        release: bool = False,
        question: str = "",
        suggestions_json: str = "[]",
        outcome: str = "",
        summary: str = "",
        readback_json: str = "",
        related_reply_id: str = "",
        dev_level: str = "",
        owner_notice: str = "",
        same_as: str = "",
        hint: str = "",
        review_id: int | None = None,
        source_message_ids_json: str = "[]",
    ) -> str:
        """值班任务板：领一件待办（next）、记进度/释放（note）、问所有者（ask）、让员工带提示重做（rerun）或结单/交开发（finish）。"""
        fn = duty_board_fn
        if fn is None:
            from backend.modules.platform.message_operations.public import call_duty_board

            fn = call_duty_board
        clean_action = str(action or "").strip()
        if clean_action not in {"next", "note", "ask", "finish", "rerun", "escalate"}:
            return json.dumps(
                {"status": "error", "error_code": "duty_board_action_invalid", "message": "仅允许 next/note/ask/finish/rerun/escalate"},
                ensure_ascii=False,
            )
        kwargs: dict[str, Any] = {}
        if clean_action == "next":
            kwargs["preview"] = bool(preview)
        else:
            kwargs["task_id"] = str(task_id or "").strip()
            kwargs["claim_token"] = str(claim_token or "").strip()
        if clean_action == "note":
            kwargs["note"] = str(note or "")
            kwargs["release"] = bool(release)
        elif clean_action == "ask":
            kwargs["question"] = str(question or "")
            try:
                kwargs["suggestions"] = _parse_json_arg(suggestions_json, expected_type=list, field_name="suggestions_json")
            except (ValueError, json.JSONDecodeError) as exc:
                return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        elif clean_action == "finish":
            kwargs["outcome"] = str(outcome or "").strip()
            kwargs["summary"] = str(summary or "")
            if str(readback_json or "").strip():
                try:
                    kwargs["readback"] = json.loads(readback_json)
                except json.JSONDecodeError as exc:
                    return json.dumps({"status": "error", "message": f"readback_json 非法: {exc}"}, ensure_ascii=False)
            if str(dev_level or "").strip():
                kwargs["dev_level"] = str(dev_level).strip()
            if str(related_reply_id or "").strip():
                kwargs["related_reply_id"] = str(related_reply_id).strip()
            if str(owner_notice or "").strip():
                kwargs["owner_notice"] = str(owner_notice).strip()
            if str(same_as or "").strip():
                kwargs["same_as"] = str(same_as).strip()
        elif clean_action == "rerun":
            kwargs["hint"] = str(hint or "")
            if review_id is not None:
                kwargs["review_id"] = int(review_id)
            if str(source_message_ids_json or "").strip() not in {"", "[]"}:
                try:
                    kwargs["source_message_ids"] = _parse_json_arg(
                        source_message_ids_json, expected_type=list, field_name="source_message_ids_json"
                    )
                except (ValueError, json.JSONDecodeError) as exc:
                    return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        elif clean_action == "escalate":
            kwargs["task_key"] = str(task_id or "").strip()
            kwargs["question"] = str(question or "")
            try:
                kwargs["suggestions"] = _parse_json_arg(suggestions_json, expected_type=list, field_name="suggestions_json")
            except (ValueError, json.JSONDecodeError) as exc:
                return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        try:
            async with sf() as session:
                result = await fn(session, action=clean_action, **kwargs)
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "duty_board_failed", "message": str(exc)}, ensure_ascii=False)

    async def platform_query_fact(fact_id: str, params_json: str = "{}") -> str:
        """只读：查询平台已登记的业务事实（如 current_anomalies_and_attention 或案情投影）。"""
        fn = fact_query_fn
        if fn is None:
            from .business_fact_query_service import run_fact_query

            fn = run_fact_query
        try:
            params = _parse_json_arg(params_json, expected_type=dict, field_name="params_json")
            async with sf() as session:
                result = await fn(session, fact_id=str(fact_id or "").strip(), params=params)
            return json.dumps(result, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "fact_query_failed", "message": str(exc)}, ensure_ascii=False)

    async def trace_document_chain(doctype: str, name: str, max_depth: int = 2) -> str:
        """只读：追踪任意 ERPNext 单据的上下游单据链、真实附件与时间线。"""
        ctx = BotTurnContext(claims=internal_claims, erp_read_fn=erp_read_fn)
        return await _invoke_trace_document_chain(ctx, doctype=doctype, name=name, max_depth=max_depth)

    async def readonly_compute(code: str, data_json: str = "") -> str:
        """隔离只读精确计算器。"""
        ctx = BotTurnContext(claims=internal_claims)
        return await _invoke_readonly_compute(ctx, code=code, input_result_indexes_json="[]", data_json=data_json)

    async def agent_view_source_images(message_id: int, before: int = 8, after: int = 8) -> Any:
        """只读：读取指定来源消息及其前后相邻消息的原图元数据与受控图像证据。"""
        from backend.modules.platform.agent_runtime.public import read_source_image_batch

        try:
            async with sf() as session:
                batch = await read_source_image_batch(
                    session,
                    message_id=int(message_id),
                    before=max(0, min(int(before), 20)),
                    after=max(0, min(int(after), 20)),
                )
                await session.rollback()
            if native_images:
                from mcp.types import CallToolResult, ImageContent, TextContent

                from .bizhub_mcp_service import separate_source_images

                images = separate_source_images(batch)
                summary = json.dumps({"status": "ok", "read_only": True, **batch}, ensure_ascii=False, default=str)
                content = [TextContent(type="text", text=summary)]
                for image in images:
                    content.append(TextContent(type="text", text=image["label"]))
                    content.append(ImageContent(type="image", mimeType=image["mime_type"], data=image["data"]))
                return CallToolResult(content=content)
            return json.dumps({"status": "ok", "read_only": True, **batch}, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "source_images_read_failed", "message": str(exc)}, ensure_ascii=False)

    async def original_source_read(
        source_kind: str = "todo_attachment", source_id: str = "", file_index: int = 0,
        page: int | None = None, page_start: int | None = None, page_end: int | None = None,
        sheet: str = "", start_row: int | None = None, row_start: int | None = None, row_end: int | None = None,
    ) -> Any:
        """只读：按页/按表行窗口精读待办挂载的私有原件（todo_attachment 支持 .xls/.xlsx/.doc/.docx/.pdf/.ofd/图片）。"""
        from backend.modules.platform.agent_runtime.public import read_original_source

        images: list[dict[str, Any]] = []

        async def collect_image(item: dict[str, Any]) -> None:
            # 共用交图函数 emit_original_image 的约定是“调用输出口”，交出 data_url 和 mime_type。
            images.append(item)

        raw_p = {"source_kind": source_kind, "source_id": source_id, "file_index": file_index, "page": page,
                 "page_start": page_start, "page_end": page_end, "sheet": sheet or None,
                 "start_row": start_row, "row_start": row_start, "row_end": row_end}
        call_params = {k: v for k, v in raw_p.items() if v is not None}
        try:
            async with sf() as session:
                payload = await read_original_source(
                    session, params=call_params,
                    tool_results=[{"todo_name": source_id, "bizhub_todo_key": source_id}], native_output_sink=collect_image,
                )
                await session.rollback()
            if native_images and images:
                from mcp.types import CallToolResult, ImageContent, TextContent
                content: list[Any] = [TextContent(type="text", text=json.dumps(payload, ensure_ascii=False, default=str))]
                for img in images:
                    content.append(ImageContent(
                        type="image", mimeType=img["mime_type"], data=img["data_url"].partition(";base64,")[2],
                    ))
                return CallToolResult(content=content)
            return json.dumps(payload, ensure_ascii=False, default=str)
        except Exception as exc:  # noqa: BLE001
            return json.dumps({"status": "error", "error_code": "original_source_read_failed", "message": str(exc)}, ensure_ascii=False)

    async def agent_list_correction_datasets(dataset_key: str = "") -> str:
        """只读：列出已登记的受控更正数据集及其可改/可新建字段。"""
        from backend.modules.platform.evidence.public import edit_dataset_specs

        specs = edit_dataset_specs()
        wanted = str(dataset_key or "").strip()
        if wanted:
            spec = _resolve_correction_dataset_spec(specs, wanted)
            if spec is None:
                return json.dumps({"status": "error", "error_code": "dataset_not_found", "dataset_key": wanted}, ensure_ascii=False)
            items = [spec]
        else:
            items = [specs[key] for key in sorted(specs)]
        rows = [_format_correction_dataset_row(s) for s in items]
        return json.dumps({"status": "ok", "count": len(rows), "datasets": rows}, ensure_ascii=False, default=str)

    def _event_allowed_review_keys(event: Mapping[str, Any]) -> set[str]:
        keys = {str(event.get("event_key") or "").strip()}
        for member in event.get("members") or ():
            if isinstance(member, Mapping):
                keys.add(str(member.get("event_key") or "").strip())
        keys.discard("")
        return keys

    def _event_allowed_wechat_source_ids(event: Mapping[str, Any]) -> set[str]:
        ids = {str(event.get("source_id") or "").strip()}
        for item in event.get("batch") or ():
            ids.add(str(item or "").strip())
        for member in event.get("members") or ():
            if isinstance(member, Mapping):
                ids.add(str(member.get("source_id") or "").strip())
        incident = str(event.get("incident_key") or "")
        if "wechat:" in incident:
            _, _, tail = incident.rpartition("wechat:")
            if tail.strip().isdigit():
                ids.add(tail.strip())
        ids.discard("")
        return ids

    async def agent_continue_answered_review(
        task_id: str,
        claim_token: str,
        event_key: str,
        review_id: int,
        source_message_id: int = 0,
        answer_id: str = "",
        resolution_json: str = "{}",
        mode: str = "preview",
        answer_text: str = "",
        allow_business_write: bool = False,
    ) -> str:
        """按当前租约内本人实际答复（owner-words:<id>）或值班台重读核实的本任务/同群原消息证据（source-evidence:<id>[,<id>...]）续办待审单。"""
        from backend.modules.platform.agent_runtime.public import (
            AnsweredReviewExecutionError,
            run_answered_wechat_review_transaction,
        )
        from backend.modules.platform.source_ingress.public import refresh_wechat_presentations_for_sources_safely
        from .mcp_capabilities import mcp_interface_slots

        _ = allow_business_write
        clean_mode = str(mode or "preview").strip()
        clean_event_key = str(event_key or "").strip()
        try:
            if clean_mode not in {"preview", "apply", "readback"}:
                raise _RelayRefused("invalid_arguments", "mode 只能是 preview、apply 或 readback。")
            try:
                clean_review_id = int(review_id)
                clean_source_message_id = int(source_message_id or 0)
            except (TypeError, ValueError) as exc:
                raise _RelayRefused("invalid_arguments", "review_id 和 source_message_id 要填数字。") from exc
            resolution = _relay_json_arg(resolution_json, "resolution_json")
            async with sf() as session:
                event, reply, canonical_answer_id = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text, allow_source_evidence=True,
                )
            if clean_event_key not in _event_allowed_review_keys(event) or clean_event_key != f"wechat-review:{clean_review_id}":
                raise _RelayRefused(
                    "target_out_of_scope",
                    "event_key 和 review_id 要填本件领到的那张待审（event.members 里的 wechat-review:<待审号>），别的待审不在本件里。",
                )
            if clean_source_message_id > 0:
                allowed_sources = _event_allowed_wechat_source_ids(event)
                if allowed_sources and str(clean_source_message_id) not in allowed_sources:
                    raise _RelayRefused("target_out_of_scope", "source_message_id 不是本件的来源消息（event.batch 和各待审的 source_id）。")
        except _RelayRefused as exc:
            return _refused_json("agent_continue_answered_review", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_continue_answered_review verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        try:
            slots = mcp_interface_slots()
            result = await run_answered_wechat_review_transaction(
                sf,
                event_key=clean_event_key,
                review_id=clean_review_id,
                source_message_id=clean_source_message_id,
                answer_id=canonical_answer_id,
                answer_text=reply,
                resolution=resolution or None,
                mode=clean_mode,
                inventory_provider=slots.answered_review_inventory,
                refresh_presentations=refresh_wechat_presentations_for_sources_safely,
            )
            return json.dumps(result, ensure_ascii=False, default=str)
        except AnsweredReviewExecutionError as exc:
            return json.dumps(
                {"status": "error", "error_code": exc.code, "message": exc.message},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_continue_answered_review failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "answered_review_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    async def agent_relay_owner_correction(
        answer_id: str,
        task_id: str,
        claim_token: str,
        dataset_key: str,
        row_key: str = "",
        patch_json: str = "{}",
        expected_original_json: str = "{}",
        mode: str = "preview",
        expected_preview_hash: str = "",
        acknowledge_warnings: bool = False,
        allow_business_write: bool = False,
        void: bool = False,
        create: bool = False,
        replace: bool = False,
        use_current_names: bool = False,
        answer_text: str = "",
    ) -> str:
        """按已领任务的本人答复或来源证据更正、补记。source-evidence:消息号用 answer_text 写核对结论。执行须传预览指纹和 allow_business_write=true。
        待审续办被校验卡住、事实已查清的，也用这里把账写进原生单（凭本件来源消息写成的单自动挂回该消息），再按已入账结掉待审。"""
        from backend.modules.platform.evidence.public import (
            BusinessEditError,
            edit_dataset_specs,
            run_owner_correction_relay,
        )

        clean_mode = str(mode or "preview").strip()
        clean_dataset_key = str(dataset_key or "").strip()
        clean_row_key = str(row_key or "").strip()
        if clean_mode == "apply" and not allow_business_write:
            return _denied_json("agent_relay_owner_correction", "执行 apply 写入必须显式传 allow_business_write=true。")
        try:
            if clean_mode not in {"preview", "apply"}:
                raise _RelayRefused("invalid_arguments", "mode 只能是 preview 或 apply。")
            if sum((create, void, replace)) > 1:
                raise _RelayRefused("invalid_arguments", "create、void、replace 一次只能选一个。")
            if not create and not clean_row_key:
                raise _RelayRefused("invalid_arguments", "改、作废、换单要填 row_key；新建才留空并传 create=true。")
            patch = _relay_json_arg(patch_json, "patch_json")
            expected_original = _relay_json_arg(expected_original_json, "expected_original_json")
            spec = _resolve_correction_dataset_spec(edit_dataset_specs(), clean_dataset_key)
            if spec is None:
                raise _RelayRefused(
                    "dataset_not_supported",
                    f"没有数据集 {clean_dataset_key}；用 agent_list_correction_datasets 查清单，专门数据集没有的用通用更正 erpnext.document。",
                )
            async with sf() as session:
                event, reply, canonical_answer_id, evidence_texts = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text,
                    allow_source_evidence=True, include_evidence=True,
                )
                evidence_ids = None
                if canonical_answer_id.startswith("source-evidence:"):
                    evidence_ids = [int(mid) for mid in canonical_answer_id.partition(":")[2].split(",")]
                    if not reply:
                        raise _RelayRefused("invalid_arguments", "凭来源证据办要在 answer_text 写一句来源核对结论。")
                await _require_correction_target_in_scope(
                    session,
                    event=event,
                    spec=spec,
                    row_key=clean_row_key,
                    evidence_texts=tuple(evidence_texts or ()),
                    create=create,
                    patch=patch,
                    owner_reply="" if evidence_ids else reply,
                    task_key=str(task_id or "").strip(),
                )
        except _RelayRefused as exc:
            return _refused_json("agent_relay_owner_correction", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_correction verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        try:
            result = await run_owner_correction_relay(
                sf,
                dataset_key=str(getattr(spec, "key", "") or clean_dataset_key),
                row_key=clean_row_key,
                patch=patch or None,
                expected_original=expected_original or None,
                owner_quote=reply,
                relay_agent="cloud-duty-desk",
                relay_session_ref=f"{str(task_id or '').strip()}:{canonical_answer_id}",
                mode=clean_mode,
                expected_preview_hash=str(expected_preview_hash or "").strip() or None,
                acknowledge_warnings=bool(acknowledge_warnings),
                void=bool(void),
                create=bool(create),
                replace=bool(replace),
                use_current_names=bool(use_current_names),
                requested_by="值班台" if evidence_ids else "owner",
                evidence_message_ids=evidence_ids,
            )
            if clean_mode == "apply" and evidence_ids and not void and isinstance(result, dict) \
                    and result.get("mode") == "apply":
                if linked := await _link_correction_to_sources(
                        spec, clean_row_key, result, patch=patch, event=event, evidence_ids=evidence_ids,
                        task_key=str(task_id or "").strip(), create=bool(create)):
                    result = {**result, "source_link": linked}
            return json.dumps(result, ensure_ascii=False, default=str)
        except BusinessEditError as exc:
            return json.dumps(
                {"status": "error", "error_code": f"owner_correction_relay_{exc.code}", "message": str(exc)},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_correction failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "owner_correction_relay_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    async def agent_relay_owner_workbench_entry(
        answer_id: str,
        task_id: str,
        claim_token: str,
        message_id: int,
        record_type: str,
        payload_json: str,
        mode: str = "preview",
        expected_preview_hash: str = "",
        answer_text: str = "",
    ) -> str:
        """只预演当前本人答复或已核实本任务/同群原消息证据指向的目标，提交须回站内确认。"""
        from backend.modules.platform.source_ingress.public import (
            WorkbenchEntryRelayError,
            run_owner_workbench_entry_relay,
        )

        clean_mode = str(mode or "preview").strip()
        try:
            if clean_mode != "preview":
                raise _RelayRefused("invalid_arguments", "给消息补记在这里只能 mode=preview，提交要回站内由本人确认。")
            try:
                clean_message_id = int(message_id)
            except (TypeError, ValueError) as exc:
                raise _RelayRefused("invalid_arguments", "message_id 要填来源消息号（数字）。") from exc
            payload = _relay_json_arg(payload_json, "payload_json")
            async with sf() as session:
                event, reply, canonical_answer_id = await _claimed_basis(
                    session, task_id, claim_token, answer_id, answer_text=answer_text, allow_source_evidence=True,
                )
            if not any(key.startswith("wechat") for key in _event_allowed_review_keys(event)):
                raise _RelayRefused("target_out_of_scope", "给消息补记只用于群消息来的任务，这件不是。")
            if str(clean_message_id) not in _event_allowed_wechat_source_ids(event):
                raise _RelayRefused("target_out_of_scope", "message_id 不是本件的来源消息（event.batch 和各待审的 source_id）。")
        except _RelayRefused as exc:
            return _refused_json("agent_relay_owner_workbench_entry", exc)
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_workbench_entry verify failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "duty_board_unavailable", "message": str(exc)},
                ensure_ascii=False,
            )

        is_source_evidence = canonical_answer_id.startswith("source-evidence:")
        evidence_ids = (
            [int(part) for part in canonical_answer_id[len("source-evidence:"):].split(",") if part.isdigit()]
            if is_source_evidence
            else None
        )
        effective_quote = (reply or "只读预览") if is_source_evidence else reply
        try:
            result = await run_owner_workbench_entry_relay(
                sf,
                message_id=clean_message_id,
                record_type=str(record_type or "").strip(),
                payload=payload or None,
                owner_quote=effective_quote,
                relay_agent="cloud-duty-desk",
                mode=clean_mode,
                expected_preview_hash=str(expected_preview_hash or "").strip() or None,
                requested_by=None if is_source_evidence else "owner",
                evidence_message_ids=evidence_ids,
            )
            return json.dumps(result, ensure_ascii=False, default=str)
        except WorkbenchEntryRelayError as exc:
            return json.dumps(
                {"status": "error", "error_code": f"workbench_entry_relay_{exc.code}", "message": str(exc)},
                ensure_ascii=False,
            )
        except Exception as exc:  # noqa: BLE001
            logger.warning("agent_relay_owner_workbench_entry failed: %s", exc)
            return json.dumps(
                {"status": "error", "error_code": "workbench_entry_relay_failed", "message": str(exc)},
                ensure_ascii=False,
            )

    return {
        "duty_board": duty_board,
        "agent_continue_answered_review": agent_continue_answered_review,
        "agent_relay_owner_correction": agent_relay_owner_correction,
        "agent_relay_owner_workbench_entry": agent_relay_owner_workbench_entry,
        "platform_query_fact": platform_query_fact,
        "agent_view_source_images": agent_view_source_images,
        "original_source_read": original_source_read,
        "agent_list_correction_datasets": agent_list_correction_datasets,
        TRACE_DOCUMENT_CHAIN_TOOL: trace_document_chain,
        READONLY_COMPUTE_TOOL: readonly_compute,
    }


def build_duty_desk_inprocess_tools(
    *,
    session_factory: Any | None = None,
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> list[Callable[..., Any]]:
    """为云端值班台 ``agno_api`` 轨构造进程内工具列表（ERPNext 只读工具＋一级受控值班工具）。"""
    from .bot_cluster_catalog import READONLY_ERP_TOOLS
    from .bot_cluster_team import build_agno_tools

    turn_ctx = BotTurnContext(
        claims={"auth_source": "internal_duty_desk", "read_only": True, "permissions": []},
        erp_read_fn=erp_read_fn,
        readonly_sql_fn=readonly_sql_fn,
    )
    erp_tools = build_agno_tools(READONLY_ERP_TOOLS, turn_ctx)
    handlers = _build_duty_desk_handlers(
        session_factory=session_factory,
        erp_read_fn=erp_read_fn,
        readonly_sql_fn=readonly_sql_fn,
        duty_board_fn=duty_board_fn,
        fact_query_fn=fact_query_fn,
    )
    return [*erp_tools, *handlers.values()]


def build_internal_duty_mcp_server(
    *,
    session_factory: Any | None = None,
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
    duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
) -> FastMCP:
    """构建仅限本机回环访问的值班台内部 MCP 服务器（严禁挂载到公网路由）。"""

    mcp = FastMCP(
        name="bizhub-duty-internal",
        instructions="BizHub 云端值班台回环专用受控 MCP（只读深查＋一级受控 Owner 入口，无 shell/改代码/裸写库工具）。",
        stateless_http=True,
        json_response=True,
        streamable_http_path="/mcp",
        transport_security=TransportSecuritySettings(
            enable_dns_rebinding_protection=True,
            allowed_hosts=["127.0.0.1:*", "localhost:*", "[::1]:*"],
            allowed_origins=["http://127.0.0.1:*", "http://localhost:*", "http://[::1]:*"],
        ),
    )
    handlers = _build_duty_desk_handlers(
        native_images=True,
        session_factory=session_factory,
        erp_read_fn=erp_read_fn,
        readonly_sql_fn=readonly_sql_fn,
        duty_board_fn=duty_board_fn,
        fact_query_fn=fact_query_fn,
    )
    for name, fn in handlers.items():
        mcp.tool(name=name)(fn)
    return mcp


class _LoopbackBearerGuardASGI:
    """ASGI 强隔离门禁：仅放行本机回环来源、无代理转发头且携带有效一次性 Bearer 令牌的请求。"""

    def __init__(self, inner_app: Any, *, token: str) -> None:
        self._inner = inner_app
        self._token = str(token)

    async def __call__(self, scope: dict[str, Any], receive: Any, send: Any) -> None:
        scope_type = scope.get("type")
        if scope_type == "lifespan":
            await self._inner(scope, receive, send)
            return
        if scope_type != "http":
            if scope_type == "websocket":
                await send({"type": "websocket.close", "code": 4403})
            return

        client = scope.get("client")
        client_host = str(client[0] or "").strip() if isinstance(client, (tuple, list)) and client else ""
        if client_host not in _LOOPBACK_CLIENT_HOSTS:
            await self._reject(send, status=403, code="loopback_only", message="internal duty MCP accepts loopback clients only")
            return

        headers = {k.lower(): v for k, v in (scope.get("headers") or ())}
        if any(hdr in headers for hdr in _FORBIDDEN_PROXY_HEADERS):
            await self._reject(send, status=403, code="proxy_headers_forbidden", message="proxied requests are forbidden on internal duty MCP")
            return

        auth_raw = headers.get(b"authorization", b"").decode("latin-1").strip()
        scheme, _, presented = auth_raw.partition(" ")
        if scheme.lower() != "bearer" or not presented or not hmac.compare_digest(presented.strip(), self._token):
            await self._reject(send, status=401, code="invalid_internal_token", message="missing or invalid internal duty bearer token")
            return

        await self._inner(scope, receive, send)

    @staticmethod
    async def _reject(send: Any, *, status: int, code: str, message: str) -> None:
        body = json.dumps({"status": "error", "error_code": code, "message": message}).encode("utf-8")
        await send({
            "type": "http.response.start",
            "status": status,
            "headers": [
                (b"content-type", b"application/json"),
                (b"cache-control", b"no-store"),
                (b"content-length", str(len(body)).encode("ascii")),
            ],
        })
        await send({"type": "http.response.body", "body": body})


class LoopbackDutyMcpServer:
    """随单次 ``acp_cli`` 值班临时启停的 ``127.0.0.1`` 回环专用 MCP 服务端（用完即毁）。"""

    def __init__(
        self,
        *,
        token: str | None = None,
        session_factory: Any | None = None,
        erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
        readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None,
        duty_board_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
        fact_query_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None,
    ) -> None:
        self.token = str(token or secrets.token_urlsafe(32))
        self._mcp = build_internal_duty_mcp_server(
            session_factory=session_factory,
            erp_read_fn=erp_read_fn,
            readonly_sql_fn=readonly_sql_fn,
            duty_board_fn=duty_board_fn,
            fact_query_fn=fact_query_fn,
        )
        self._inner_starlette = self._mcp.streamable_http_app()
        self.asgi_app = _LoopbackBearerGuardASGI(self._inner_starlette, token=self.token)
        self._sock: socket.socket | None = None
        self._server: Any = None
        self._serve_task: asyncio.Task[None] | None = None
        self.port: int = 0

    @property
    def url(self) -> str:
        return f"http://127.0.0.1:{self.port}/mcp"

    async def __aenter__(self) -> "LoopbackDutyMcpServer":
        import uvicorn

        sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", 0))
        sock.listen(16)
        sock.setblocking(False)
        self._sock = sock
        self.port = int(sock.getsockname()[1])

        config = uvicorn.Config(
            self.asgi_app,
            host="127.0.0.1",
            port=self.port,
            log_level="warning",
            access_log=False,
            lifespan="on",
        )
        server = uvicorn.Server(config)
        # 后台子服务不抢主进程信号处理。
        server.capture_signals = contextlib.nullcontext  # type: ignore[method-assign]
        self._server = server
        self._serve_task = asyncio.create_task(server.serve(sockets=[sock]))
        for _ in range(100):
            if server.started:
                break
            if self._serve_task.done():
                exc = self._serve_task.exception()
                raise RuntimeError(f"LoopbackDutyMcpServer failed to start: {exc}")
            await asyncio.sleep(0.02)
        if not server.started:
            await self.__aexit__(None, None, None)
            raise RuntimeError("LoopbackDutyMcpServer startup timed out")
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        del exc_type, exc, tb
        if self._server is not None:
            self._server.should_exit = True
        if self._serve_task is not None:
            with contextlib.suppress(Exception):
                await asyncio.wait_for(self._serve_task, timeout=5.0)
            if not self._serve_task.done():
                self._serve_task.cancel()
                with contextlib.suppress(Exception):
                    await self._serve_task
        if self._sock is not None:
            with contextlib.suppress(OSError):
                self._sock.close()
        self._server = None
        self._serve_task = None
        self._sock = None


__all__ = [
    "INTERNAL_DUTY_MCP_LEVEL1_OWNER_TOOLS",
    "INTERNAL_DUTY_MCP_READ_TOOLS",
    "INTERNAL_DUTY_MCP_TOOLS",
    "LoopbackDutyMcpServer",
    "PUBLIC_MCP_ADMIN_SQL_TOOL",
    "PUBLIC_MCP_ALL_TOOLS",
    "PUBLIC_MCP_PREVIEW_TOOLS",
    "PUBLIC_MCP_READONLY_TOOLS",
    "build_duty_desk_inprocess_tools",
    "build_internal_duty_mcp_server",
    "build_public_bot_mcp_server",
    "can_use_write_preview",
    "handle_public_bot_mcp_request",
]
