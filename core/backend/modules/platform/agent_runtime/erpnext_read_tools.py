"""ERPNext 只读查账工具（直连进程内共享连接池）：连接、权限隔离、报表自发现与错误透传只此一处，读单、总监共用。

- 采用按事件循环共享的 ``httpx.AsyncClient`` 连接池直调 Frappe 原生只读 REST/RPC 端点，
  淘汰旧 SDK 逐次建连握手慢壳；
- 强制按角色使用最小权限只读服务钥匙（``reader`` / ``director``），绝不退回默认写账钥匙；
- “调用方法”只放行白名单只读方法（分组求和、计数、取值、跑报表、读报表脚本定义）。
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Mapping
import json
import re
import time
from types import SimpleNamespace
from typing import Any
from urllib.parse import quote, urlencode
import weakref

import httpx

READ_TOOLS = ("search_doctypes", "get_doctype_schema", "list_documents", "get_document", "count_documents")
REPORT_DISCOVERY_TOOLS = ("search_reports", "get_report_meta")
DIRECTOR_READ_TOOLS = (*READ_TOOLS, *REPORT_DISCOVERY_TOOLS)
CALL_METHOD = "call_method"
# Frappe 表单“关联”栏用的官方方法：先核目标单权限，再把有链接栏指到这张单的单据按类型带回（自定义单据同样算）。
LINKED_DOCS_METHOD = "frappe.desk.form.linked_with.get"
READ_METHODS = frozenset({
    "frappe.client.get_list",
    "frappe.client.get_count",
    "frappe.client.get_value",
    "frappe.desk.query_report.run",
    "frappe.desk.query_report.get_script",
    LINKED_DOCS_METHOD,
})
# 哪个助手用哪把钥匙：读单、总监各用自己的账号，没配就停，不退回用别的钥匙。
_ROLE_TOKENS = {
    "reader": "erpnext_reader_agent_api_token",
    "director": "erpnext_director_agent_api_token",
}

ERP_CALL_TIMEOUT_SECONDS = 30.0
ERP_LIST_MAX_ROWS = 100
ERP_REPORT_SEARCH_MAX_ROWS = 50
_MAX_QUERY_CHARS = 4000
_LAYOUT_FIELDS = frozenset({"Section Break", "Column Break", "Tab Break", "HTML", "Button", "Fold"})
_REPORT_LIST_FIELDS = ("name", "report_name", "ref_doctype", "report_type", "module", "is_standard", "prepared_report")
_QUERY_PLACEHOLDER_RE = re.compile(r"%\(([A-Za-z0-9_]+)\)s")
_ABS_PATH_RE = re.compile(r'(?:File\s+"[^"]+",\s*line\s*\d+[^\n]*|/(?:home|Users|opt|var|srv|app|etc|usr|tmp)/[^\s"\'<>:,;)]+)')
_HTML_TAG_RE = re.compile(r"<[^>]+>")

# 供 simple_reader 等历史会话接口零改动复用的工具定义（与 Frappe 原生只读工具参数一致）。
_DIRECT_TOOL_DEFINITIONS: dict[str, dict[str, Any]] = {
    "search_doctypes": {
        "description": "Search DocType names that contain the query string, or any of a list of them. Returns up to limit names (default 50), without child tables.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"anyOf": [{"type": "string", "minLength": 1}, {"type": "array", "items": {"type": "string", "minLength": 1}, "minItems": 1}]},
                "limit": {"type": "integer", "minimum": 1, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    "get_doctype_schema": {
        "description": "Get fields, child tables, and metadata of one DocType.",
        "inputSchema": {
            "type": "object",
            "properties": {"doctype": {"type": "string", "minLength": 1}},
            "required": ["doctype"],
            "additionalProperties": False,
        },
    },
    "list_documents": {
        "description": "List documents like frappe.get_list.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doctype": {"type": "string", "minLength": 1},
                "filters": {},
                "fields": {"type": "array", "items": {"type": "string"}},
                "order_by": {"type": "string"},
                "start": {"type": "integer", "minimum": 0, "default": 0},
                "limit": {"type": "integer", "minimum": 1, "default": 20},
            },
            "required": ["doctype"],
            "additionalProperties": False,
        },
    },
    "get_document": {
        "description": "Get one document with its child tables.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doctype": {"type": "string", "minLength": 1},
                "name": {"anyOf": [{"type": "string", "minLength": 1}, {"type": "integer"}]},
            },
            "required": ["doctype", "name"],
            "additionalProperties": False,
        },
    },
    "count_documents": {
        "description": "Count documents matching optional filters.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "doctype": {"type": "string", "minLength": 1},
                "filters": {},
            },
            "required": ["doctype"],
            "additionalProperties": False,
        },
    },
    "call_method": {
        "description": "Call an allowlisted read-only Frappe whitelisted method.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "method": {"type": "string", "minLength": 1},
                "args": {"type": "object", "default": {}},
            },
            "required": ["method"],
            "additionalProperties": False,
        },
    },
    "search_reports": {
        "description": "Search enabled ERPNext Reports by keyword or module.",
        "inputSchema": {
            "type": "object",
            "properties": {
                "query": {"type": "string", "default": ""},
                "module": {"type": "string", "default": ""},
                "limit": {"type": "integer", "minimum": 1, "maximum": 50, "default": 50},
            },
            "additionalProperties": False,
        },
    },
    "get_report_meta": {
        "description": "Read a Report's ref_doctype, report_type, prepared_report flag, and declared filters.",
        "inputSchema": {
            "type": "object",
            "properties": {"report_name": {"type": "string", "minLength": 1}},
            "required": ["report_name"],
            "additionalProperties": False,
        },
    },
}


class _ErpReadCallError(RuntimeError):
    """ERPNext 原生只读接口返回的结构化错误，保留状态码、异常类与恢复提示。"""

    def __init__(
        self,
        message: str,
        *,
        error_code: str = "erp_error",
        erp_exc_type: str = "",
        recovery_hint: str = "",
    ) -> None:
        super().__init__(message)
        self.error_code = error_code
        self.erp_exc_type = erp_exc_type
        self.recovery_hint = recovery_hint


_SHARED_HTTP_POOLS: weakref.WeakKeyDictionary[
    asyncio.AbstractEventLoop,
    dict[tuple[str, str, str], tuple[httpx.AsyncClient, AsyncGenerator[None, None]]],
] = weakref.WeakKeyDictionary()


def _shared_read_http(base_url: str, *, site: str, token: str) -> httpx.AsyncClient:
    """同一事件循环内按站点与只读角色共用一个 keep-alive 连接池；循环关闭时自动释放，杜绝 CLOSE-WAIT 泄漏。"""
    loop = asyncio.get_running_loop()
    pools = _SHARED_HTTP_POOLS.setdefault(loop, {})
    key = (base_url, site, token)
    pool = pools.get(key)
    if pool is not None and not pool[0].is_closed:
        return pool[0]

    headers = {"Authorization": f"token {token}", "Accept": "application/json"}
    if site:
        headers["Host"] = site
    client = httpx.AsyncClient(base_url=base_url, headers=headers, timeout=ERP_CALL_TIMEOUT_SECONDS, trust_env=False)

    async def close_on_loop_shutdown() -> AsyncGenerator[None, None]:
        try:
            yield
        finally:
            current = pools.get(key)
            if current is not None and current[0] is client:
                del pools[key]
            await client.aclose()

    cleanup = close_on_loop_shutdown()
    next(anext(cleanup).__await__(), None)
    pools[key] = (client, cleanup)
    return client


def _role_connection_spec(role: str) -> tuple[str, str, str] | None:
    """按只读角色读取 ERPNext 地址与最小权限服务钥匙；未配返回 ``None``，绝不退回默认写账钥匙。"""
    from backend.config import settings

    token_attr = _ROLE_TOKENS.get(role)
    if not token_attr:
        return None
    base_url = str(settings.erpnext_base_url or "").strip().rstrip("/")
    token = str(getattr(settings, token_attr) or "").strip()
    if not token and role == "director" and settings.generic_runtime:
        token = str(settings.erpnext_reader_agent_api_token or "").strip()
    if not (base_url and token):
        return None
    site = str(settings.erpnext_site or "").strip()
    return base_url, site, token


def _extract_frappe_server_message(response: httpx.Response) -> str:
    """与 Frappe 原生报错格式一致提取核心拒收消息，避免把普通提示误报为主错。"""
    try:
        payload = response.json()
    except ValueError:
        return response.text[:300]
    if not isinstance(payload, dict):
        return str(payload)[:300]
    messages = payload.get("_server_messages")
    if messages:
        try:
            parsed = [json.loads(item) for item in json.loads(messages)]
        except (TypeError, ValueError):
            parsed = []
        if parsed:
            chosen = (
                [item for item in parsed if isinstance(item, dict) and item.get("raise_exception")]
                or [item for item in parsed if isinstance(item, dict) and item.get("indicator") == "red"]
                or [item for item in parsed if isinstance(item, dict) and not item.get("alert")]
                or [item for item in parsed if isinstance(item, dict)]
            )
            if chosen:
                return "；".join(str(item.get("message", "")) for item in chosen)[:500]
    return str(payload.get("exception") or payload.get("exc_type") or payload)[:500]


def _sanitize_error_text(raw: str) -> str:
    text = _HTML_TAG_RE.sub("", str(raw or ""))
    text = _ABS_PATH_RE.sub("[server-path]", text)
    text = re.sub(r"\s+", " ", text).strip()
    return text[:500]


def _recovery_hint_for_error(
    name: str,
    args: dict[str, Any],
    *,
    status_code: int | None,
    erp_exc_type: str,
    message: str,
) -> str:
    low_msg = message.lower()
    if status_code == 403 or erp_exc_type == "PermissionError":
        return "当前只读账号无权访问该资源或报表，请改查其他有权限的业务单据或报表。"
    if status_code == 404 or erp_exc_type == "DoesNotExistError":
        if name in ("get_report_meta", "search_reports") or (
            name == CALL_METHOD and str(args.get("method") or "") == "frappe.desk.query_report.run"
        ):
            return "目标报表不存在，请先调用 erp_search_reports 核对准确报表名。"
        return "目标单据类型或单号不存在，请先调用 erp_search_doctypes 或 erp_list_documents 核对准确名称。"
    if name == CALL_METHOD and str(args.get("method") or "") == "frappe.desk.query_report.run":
        return "报表参数缺失或格式不符，请先调用 erp_get_report_meta 查看该报表必填及可选筛选参数，或改查对应单据。"
    if (
        name in ("list_documents", "count_documents")
        or (name == CALL_METHOD and str(args.get("method") or "") in ("frappe.client.get_list", "frappe.client.get_count"))
    ) and (
        "unknown column" in low_msg
        or "field" in low_msg
        or erp_exc_type in ("OperationalError", "DataError", "ValidationError", "SyntaxError")
    ):
        return "筛选或查询字段有误，请先调用 erp_get_doctype_schema 核对准确字段名与字段类型。"
    if status_code is not None and status_code >= 500:
        return "ERPNext 暂时返回服务端异常，请核对筛选条件后重试或换用其他查账路径。"
    return "请核对参数后重试，或切换其他只读查账工具。"


async def _erp_request_json(
    conn_spec: tuple[str, str, str] | httpx.AsyncClient,
    http_method: str,
    path: str,
    *,
    tool_name: str,
    tool_args: dict[str, Any],
    params: dict[str, Any] | None = None,
    json_body: dict[str, Any] | None = None,
) -> Any:
    """经进程内共享 ``httpx.AsyncClient`` 连接池发一次只读请求并提取结构化报错。"""
    if isinstance(conn_spec, httpx.AsyncClient):
        client = conn_spec
    else:
        base_url, site, token = conn_spec
        client = _shared_read_http(base_url, site=site, token=token)
    try:
        response = await client.request(
            http_method,
            path,
            params=params,
            json=json_body,
            timeout=ERP_CALL_TIMEOUT_SECONDS,
        )
    except httpx.TimeoutException as exc:
        raise _ErpReadCallError(
            f"ERPNext 只读查询超时（{int(ERP_CALL_TIMEOUT_SECONDS)}秒）",
            error_code="timeout",
            erp_exc_type=type(exc).__name__,
            recovery_hint="请缩小时间或单据筛选范围后重试，或改用分组聚合/列表查询。",
        ) from exc
    except httpx.HTTPError as exc:
        raise _ErpReadCallError(
            f"ERPNext 查账暂时连不上：{_sanitize_error_text(str(exc) or type(exc).__name__)}",
            error_code="network_error",
            erp_exc_type=type(exc).__name__,
            recovery_hint="账本连接暂时抖动，请稍后重试。",
        ) from exc

    if response.status_code >= 400:
        exc_type = ""
        try:
            body_json = response.json()
            if isinstance(body_json, dict):
                exc_type = str(body_json.get("exc_type") or "").strip()
        except ValueError:
            body_json = None
        msg = _sanitize_error_text(_extract_frappe_server_message(response))
        if not msg:
            msg = f"HTTP {response.status_code}"
        hint = _recovery_hint_for_error(
            tool_name,
            tool_args,
            status_code=response.status_code,
            erp_exc_type=exc_type,
            message=msg,
        )
        raise _ErpReadCallError(
            msg,
            error_code=f"http_{response.status_code}",
            erp_exc_type=exc_type,
            recovery_hint=hint,
        )

    if not response.content:
        return {}
    try:
        return response.json()
    except ValueError as exc:
        raise _ErpReadCallError(
            f"ERPNext 返回了非 JSON 响应：{_sanitize_error_text(response.text[:200])}",
            error_code="invalid_json",
            erp_exc_type="ValueError",
            recovery_hint="请核对接口与参数后重试。",
        ) from exc


def _strip_js_comments(source: str) -> str:
    """剔除 JS 单行与块注释，同时保留单/双/反引号字符串字面量内的斜杠。"""
    out: list[str] = []
    i, n = 0, len(source)
    quote_char = ""
    while i < n:
        ch = source[i]
        if quote_char:
            out.append(ch)
            if ch == "\\" and i + 1 < n:
                out.append(source[i + 1])
                i += 2
                continue
            if ch == quote_char:
                quote_char = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote_char = ch
            out.append(ch)
            i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            i += 2
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == "/" and i + 1 < n and source[i + 1] == "*":
            i += 2
            while i + 1 < n and not (source[i] == "*" and source[i + 1] == "/"):
                i += 1
            i = min(n, i + 2)
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _find_balanced_block(text: str, start_idx: int, open_ch: str, close_ch: str) -> tuple[str, int] | None:
    if start_idx >= len(text) or text[start_idx] != open_ch:
        return None
    depth = 0
    quote_char = ""
    i, n = start_idx, len(text)
    while i < n:
        ch = text[i]
        if quote_char:
            if ch == "\\" and i + 1 < n:
                i += 2
                continue
            if ch == quote_char:
                quote_char = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote_char = ch
        elif ch == open_ch:
            depth += 1
        elif ch == close_ch:
            depth -= 1
            if depth == 0:
                return text[start_idx : i + 1], i + 1
        i += 1
    return None


def _decode_js_string_literal(raw: str) -> str:
    s = raw.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"', "`"):
        inner = s[1:-1]
        if s[0] == '"':
            try:
                return str(json.loads(s))
            except ValueError:
                pass
        return (
            inner.replace("\\n", "\n")
            .replace("\\t", "\t")
            .replace("\\r", "\r")
            .replace('\\"', '"')
            .replace("\\'", "'")
            .replace("\\\\", "\\")
        )
    return s


def _parse_js_value(raw_expr: str) -> Any:
    expr = raw_expr.strip().rstrip(",").strip()
    if not expr:
        return None
    # 解包 Frappe 翻译函数 __("...") 或 __('...')
    trans = re.match(r'^__\(\s*([\'\"`].*[\'\"`])\s*(?:,.*)?\)$', expr, re.DOTALL)
    if trans:
        return _decode_js_string_literal(trans.group(1))
    if len(expr) >= 2 and expr[0] == expr[-1] and expr[0] in ("'", '"', "`"):
        return _decode_js_string_literal(expr)
    if expr.startswith("[") and expr.endswith("]"):
        items = _split_top_level(expr[1:-1], ",")
        parsed_items: list[Any] = []
        for item in items:
            if item.strip():
                val = _parse_js_value(item)
                if val is not None:
                    parsed_items.append(val)
        return parsed_items
    if expr in ("true", "True"):
        return True
    if expr in ("false", "False"):
        return False
    if expr in ("null", "undefined"):
        return None
    if re.fullmatch(r"-?\d+", expr):
        return int(expr)
    if re.fullmatch(r"-?\d+\.\d+", expr):
        return float(expr)
    # 常见 Frappe 动态默认值简化成可读提示
    if "get_today" in expr:
        return "<today>"
    if "get_user_default" in expr and "Company" in expr:
        return "<default_company>"
    if "year_start" in expr:
        return "<fiscal_year_start>"
    if "year_end" in expr:
        return "<fiscal_year_end>"
    if "month_start" in expr:
        return "<month_start>"
    if "month_end" in expr:
        return "<month_end>"
    if expr.startswith("function") or "=>" in expr:
        return None
    return expr[:120]


def _split_top_level(text: str, sep: str = ",") -> list[str]:
    parts: list[str] = []
    buf: list[str] = []
    depth_brace = depth_bracket = depth_paren = 0
    quote_char = ""
    i, n = 0, len(text)
    while i < n:
        ch = text[i]
        if quote_char:
            buf.append(ch)
            if ch == "\\" and i + 1 < n:
                buf.append(text[i + 1])
                i += 2
                continue
            if ch == quote_char:
                quote_char = ""
            i += 1
            continue
        if ch in ("'", '"', "`"):
            quote_char = ch
            buf.append(ch)
        elif ch == "{":
            depth_brace += 1
            buf.append(ch)
        elif ch == "}":
            depth_brace = max(0, depth_brace - 1)
            buf.append(ch)
        elif ch == "[":
            depth_bracket += 1
            buf.append(ch)
        elif ch == "]":
            depth_bracket = max(0, depth_bracket - 1)
            buf.append(ch)
        elif ch == "(":
            depth_paren += 1
            buf.append(ch)
        elif ch == ")":
            depth_paren = max(0, depth_paren - 1)
            buf.append(ch)
        elif ch == sep and depth_brace == 0 and depth_bracket == 0 and depth_paren == 0:
            parts.append("".join(buf))
            buf = []
        else:
            buf.append(ch)
        i += 1
    if buf:
        parts.append("".join(buf))
    return parts


def _parse_js_filter_object(obj_text: str) -> dict[str, Any] | None:
    inner = obj_text.strip()
    if not (inner.startswith("{") and inner.endswith("}")):
        return None
    allowed_keys = ("fieldname", "label", "fieldtype", "options", "reqd", "default")
    parsed: dict[str, Any] = {}
    for entry in _split_top_level(inner[1:-1], ","):
        entry = entry.strip()
        if not entry or ":" not in entry:
            continue
        colon_idx = -1
        quote_char = ""
        for idx, ch in enumerate(entry):
            if quote_char:
                if ch == "\\":
                    continue
                if ch == quote_char:
                    quote_char = ""
            elif ch in ("'", '"', "`"):
                quote_char = ch
            elif ch == ":":
                colon_idx = idx
                break
        if colon_idx <= 0:
            continue
        raw_key = entry[:colon_idx].strip()
        key = _decode_js_string_literal(raw_key) if raw_key[0] in ("'", '"', "`") else raw_key
        if key not in allowed_keys:
            continue
        val = _parse_js_value(entry[colon_idx + 1 :])
        if val is None or val == "":
            continue
        if key == "reqd":
            parsed["reqd"] = bool(val)
        else:
            parsed[key] = val
    if not parsed.get("fieldname"):
        return None
    return parsed


def _extract_js_report_filters(script: str) -> tuple[list[dict[str, Any]], str]:
    """从 Frappe 报表 JS 源码提取结构化 filters 列表；解析不到时仅保留 filters 附近 <=1200 字干净片段。"""
    cleaned = _strip_js_comments(str(script or ""))
    if not cleaned.strip():
        return [], ""

    filters: list[dict[str, Any]] = []
    match = re.search(r'(?:["\']?filters["\']?\s*[:=]\s*)\[', cleaned)
    if match:
        bracket_start = match.end() - 1
        block = _find_balanced_block(cleaned, bracket_start, "[", "]")
        if block is not None:
            array_text = block[0][1:-1]
            for item in _split_top_level(array_text, ","):
                obj = _parse_js_filter_object(item)
                if obj is not None:
                    filters.append(obj)
            if filters:
                return filters, ""
            snippet = re.sub(r"\s+", " ", block[0]).strip()[:1200]
            return [], snippet

    # 未匹配到静态 filters:[...] 数组时，若源码里仍提到了 filters，则仅截取干净的局部片段（绝不含 html_format）。
    fallback_match = re.search(r'\bfilters\b', cleaned)
    if fallback_match:
        start = max(0, fallback_match.start() - 80)
        snippet = re.sub(r"\s+", " ", cleaned[start : start + 1200]).strip()
        return [], snippet
    return [], ""


def _normalize_report_filter_row(row: Any) -> dict[str, Any] | None:
    if not isinstance(row, dict):
        return None
    fieldname = str(row.get("fieldname") or "").strip()
    if not fieldname:
        return None
    item: dict[str, Any] = {"fieldname": fieldname}
    for key in ("label", "fieldtype", "options", "default"):
        val = row.get(key)
        if val not in (None, ""):
            item[key] = val
    reqd_val = row.get("reqd") if "reqd" in row else row.get("mandatory")
    if reqd_val is not None:
        item["reqd"] = bool(reqd_val)
    return item


async def _execute_direct(erp: Any, name: str, args: dict[str, Any]) -> Any:
    """直调同源 Frappe 原生只读 REST/RPC 端点，保持与既有回包结构 100% 兼容。"""
    if name == "search_doctypes":
        limit = max(1, min(int(args.get("limit") or 50), 50))
        raw_query = args.get("query")
        queries = (
            [str(q).strip() for q in raw_query if str(q).strip()]
            if isinstance(raw_query, list)
            else ([str(raw_query).strip()] if raw_query not in (None, "") else [""])
        )
        found: list[str] = []
        seen: set[str] = set()
        for q in queries or [""]:
            payload = await _erp_request_json(
                erp,
                "POST",
                "/api/method/frappe.desk.search.search_link",
                tool_name=name,
                tool_args=args,
                json_body={"doctype": "DocType", "txt": q, "filters": {"istable": 0}, "page_length": limit},
            )
            rows = payload.get("message") if isinstance(payload, dict) else []
            for item in rows or []:
                val = str(item.get("value") or "").strip() if isinstance(item, dict) else str(item or "").strip()
                if val and val not in seen:
                    seen.add(val)
                    found.append(val)
        found.sort()
        return {"result": found[:limit]}

    if name == "get_doctype_schema":
        doctype = str(args.get("doctype") or "").strip()
        if not doctype:
            raise _ErpReadCallError("doctype 不能为空", error_code="invalid_params")
        payload = await _erp_request_json(
            erp,
            "GET",
            "/api/method/frappe.desk.form.load.getdoctype",
            tool_name=name,
            tool_args=args,
            params={"doctype": doctype},
        )
        docs = payload.get("docs") if isinstance(payload, dict) else None
        meta = next((doc for doc in (docs or []) if isinstance(doc, dict) and doc.get("name") == doctype), None)
        if not isinstance(meta, dict):
            raise _ErpReadCallError(
                f"未找到单据类型 {doctype} 的字段定义",
                error_code="http_404",
                erp_exc_type="DoesNotExistError",
                recovery_hint="请先调用 erp_search_doctypes 核对准确的单据类型名称。",
            )
        fields = [
            {
                k: v
                for k, v in {
                    "fieldname": field.get("fieldname"),
                    "label": field.get("label"),
                    "fieldtype": field.get("fieldtype"),
                    "options": field.get("options"),
                    "reqd": bool(field.get("reqd")),
                    "read_only": bool(field.get("read_only")),
                }.items()
                if v is not None
            }
            for field in (meta.get("fields") or [])
            if isinstance(field, dict) and field.get("fieldtype") not in _LAYOUT_FIELDS
        ]
        return {
            "module": meta.get("module"),
            "title_field": meta.get("title_field"),
            "is_submittable": bool(meta.get("is_submittable")),
            "is_single": bool(meta.get("issingle")),
            "is_child_table": bool(meta.get("istable")),
            "fields": fields,
        }

    if name == "list_documents":
        doctype = str(args.get("doctype") or "").strip()
        if not doctype:
            raise _ErpReadCallError("doctype 不能为空", error_code="invalid_params")
        limit = max(1, min(int(args.get("limit") or 20), ERP_LIST_MAX_ROWS))
        start = max(0, int(args.get("start") or 0))
        qparams: dict[str, str] = {"limit": str(limit), "start": str(start)}
        if args.get("fields"):
            qparams["fields"] = json.dumps(args["fields"], ensure_ascii=False)
        if args.get("filters") not in (None, {}, []):
            qparams["filters"] = json.dumps(args["filters"], ensure_ascii=False)
        if args.get("order_by"):
            qparams["order_by"] = str(args["order_by"])
        if len(urlencode(qparams)) > _MAX_QUERY_CHARS:
            body: dict[str, Any] = {
                "doctype": doctype,
                "limit_start": start,
                "limit_page_length": limit + 1,
            }
            if args.get("fields"):
                body["fields"] = args["fields"]
            if args.get("filters") not in (None, {}, []):
                body["filters"] = args["filters"]
            if args.get("order_by"):
                body["order_by"] = str(args["order_by"])
            payload = await _erp_request_json(
                erp,
                "POST",
                "/api/method/frappe.client.get_list",
                tool_name=name,
                tool_args=args,
                json_body=body,
            )
            rows = payload.get("message") if isinstance(payload, dict) else []
            rows_list = rows if isinstance(rows, list) else []
            return {"documents": rows_list[:limit], "has_next_page": len(rows_list) > limit}
        payload = await _erp_request_json(
            erp,
            "GET",
            f"/api/v2/document/{quote(doctype, safe='')}",
            tool_name=name,
            tool_args=args,
            params=qparams,
        )
        docs = payload.get("data") if isinstance(payload, dict) and isinstance(payload.get("data"), list) else []
        return {"documents": docs, "has_next_page": bool(payload.get("has_next_page")) if isinstance(payload, dict) else False}

    if name == "get_document":
        doctype = str(args.get("doctype") or "").strip()
        doc_name = str(args.get("name") or "").strip()
        if not doctype or not doc_name:
            raise _ErpReadCallError("doctype 与 name 均不能为空", error_code="invalid_params")
        payload = await _erp_request_json(
            erp,
            "GET",
            f"/api/v2/document/{quote(doctype, safe='')}/{quote(doc_name, safe='')}",
            tool_name=name,
            tool_args=args,
        )
        return payload.get("data") if isinstance(payload, dict) and "data" in payload else payload

    if name == "count_documents":
        doctype = str(args.get("doctype") or "").strip()
        if not doctype:
            raise _ErpReadCallError("doctype 不能为空", error_code="invalid_params")
        filters = args.get("filters")
        qparams = {"filters": json.dumps(filters, ensure_ascii=False)} if filters not in (None, {}, []) else None
        if qparams and len(urlencode(qparams)) > _MAX_QUERY_CHARS:
            payload = await _erp_request_json(
                erp,
                "POST",
                "/api/method/frappe.client.get_count",
                tool_name=name,
                tool_args=args,
                json_body={"doctype": doctype, "filters": filters},
            )
            return {"result": payload.get("message") if isinstance(payload, dict) else payload}
        payload = await _erp_request_json(
            erp,
            "GET",
            f"/api/v2/doctype/{quote(doctype, safe='')}/count",
            tool_name=name,
            tool_args=args,
            params=qparams,
        )
        return {"result": payload.get("data") if isinstance(payload, dict) and "data" in payload else payload}

    if name == CALL_METHOD:
        method = str(args.get("method") or "").strip()
        if refusal := method_refusal(name, args):
            raise _ErpReadCallError(refusal, error_code="method_not_allowed")
        method_args = args.get("args") if isinstance(args.get("args"), dict) else {}
        payload = await _erp_request_json(
            erp,
            "POST",
            f"/api/method/{method}",
            tool_name=name,
            tool_args=args,
            json_body=method_args,
        )
        if isinstance(payload, dict):
            result_val = payload.get("message", payload.get("data"))
        else:
            result_val = payload
        return {"result": result_val}

    if name == "search_reports":
        limit = max(1, min(int(args.get("limit") or ERP_REPORT_SEARCH_MAX_ROWS), ERP_REPORT_SEARCH_MAX_ROWS))
        query = str(args.get("query") or "").strip()
        module = str(args.get("module") or "").strip()
        filters: list[Any] = [["disabled", "=", 0]]
        if module:
            filters.append(["module", "like", f"%{module}%"])
        body = {
            "doctype": "Report",
            "fields": list(_REPORT_LIST_FIELDS),
            "filters": filters,
            "order_by": "module asc, name asc",
            "limit_page_length": limit + 1,
        }
        if query:
            body["or_filters"] = [
                ["name", "like", f"%{query}%"],
                ["report_name", "like", f"%{query}%"],
                ["ref_doctype", "like", f"%{query}%"],
                ["module", "like", f"%{query}%"],
            ]
        payload = await _erp_request_json(
            erp,
            "POST",
            "/api/method/frappe.client.get_list",
            tool_name=name,
            tool_args=args,
            json_body=body,
        )
        rows = payload.get("message") if isinstance(payload, dict) and isinstance(payload.get("message"), list) else []
        return {"documents": rows[:limit], "has_next_page": len(rows) > limit}

    if name == "get_report_meta":
        report_name = str(args.get("report_name") or "").strip()
        if not report_name:
            raise _ErpReadCallError("report_name 不能为空", error_code="invalid_params")
        doc_resp = await _erp_request_json(
            erp,
            "GET",
            f"/api/v2/document/Report/{quote(report_name, safe='')}",
            tool_name=name,
            tool_args=args,
        )
        doc = doc_resp.get("data") if isinstance(doc_resp, dict) and isinstance(doc_resp.get("data"), dict) else {}
        if not doc:
            raise _ErpReadCallError(
                f"未找到报表 {report_name}",
                error_code="http_404",
                erp_exc_type="DoesNotExistError",
                recovery_hint="请先调用 erp_search_reports 核对准确报表名。",
            )
        script_resp: dict[str, Any] = {}
        try:
            raw_script = await _erp_request_json(
                erp,
                "POST",
                "/api/method/frappe.desk.query_report.get_script",
                tool_name=name,
                tool_args=args,
                json_body={"report_name": report_name},
            )
            if isinstance(raw_script, dict) and isinstance(raw_script.get("message"), dict):
                script_resp = raw_script["message"]
        except _ErpReadCallError:
            script_resp = {}

        # 严禁保留 html_format（数千字 CSS/HTML 打印模板噪音）；仅提炼干净 filters 结构。
        script_text = str(script_resp.get("script") or doc.get("javascript") or "")
        js_filters, filters_snippet = _extract_js_report_filters(script_text)

        merged_filters: list[dict[str, Any]] = []
        seen_fields: set[str] = set()
        for source_rows in (doc.get("filters") or [], script_resp.get("filters") or [], js_filters):
            if not isinstance(source_rows, list):
                continue
            for item in source_rows:
                normalized = _normalize_report_filter_row(item)
                if normalized and normalized["fieldname"] not in seen_fields:
                    seen_fields.add(normalized["fieldname"])
                    merged_filters.append(normalized)

        query_text = str(doc.get("query") or "")
        query_placeholders = list(dict.fromkeys(_QUERY_PLACEHOLDER_RE.findall(query_text))) if query_text else []
        report_type = str(doc.get("report_type") or "").strip()
        ref_doctype = str(doc.get("ref_doctype") or "").strip()

        meta_payload: dict[str, Any] = {
            "name": str(doc.get("name") or report_name),
            "report_name": str(doc.get("report_name") or report_name),
            "ref_doctype": ref_doctype,
            "report_type": report_type,
            "module": str(doc.get("module") or ""),
            "is_standard": str(doc.get("is_standard") or ""),
            "prepared_report": bool(doc.get("prepared_report")),
            "filters": merged_filters,
        }
        if query_placeholders:
            meta_payload["query_placeholders"] = query_placeholders
        if not merged_filters and filters_snippet:
            meta_payload["filters_snippet"] = filters_snippet
        # 双空脚本报表防呆：无 .js 且 filters=[] 时明确提示换路查 ref_doctype，禁止盲猜参数循环。
        if report_type == "Script Report" and not merged_filters and "fieldname" not in filters_snippet:
            meta_payload["no_declared_filters_in_meta"] = True
            meta_payload["hint"] = (
                "该脚本报表未登记通用筛选参数，若空参试跑无数据，请勿盲猜参数重试，"
                f"直接改查 ref_doctype（{ref_doctype or '对应业务单据'}）相关单据。"
            )
        return meta_payload

    raise _ErpReadCallError(f"未知 ERPNext 查账工具：{name}", error_code="unknown_tool")


class _DirectErpReadSession:
    """兼容 ``simple_reader`` 既有 ``async with server:`` 协议的直连会话（复用共享 HTTP 连接池，0 MCP 握手）。"""

    def __init__(self, *, role: str, erp: Any, allowed_tools: tuple[str, ...]) -> None:
        self.role = role
        self._erp = erp
        self._allowed_tools = tuple(allowed_tools)
        self.server_initialize_result = SimpleNamespace(instructions="")

    async def __aenter__(self) -> _DirectErpReadSession:
        return self

    async def __aexit__(self, exc_type: Any, exc: Any, tb: Any) -> None:
        return None

    async def list_tools(self) -> list[Any]:
        tools: list[Any] = []
        for tool_name in self._allowed_tools:
            spec = _DIRECT_TOOL_DEFINITIONS.get(tool_name)
            if spec is None:
                continue
            tools.append(
                SimpleNamespace(
                    name=tool_name,
                    description=spec["description"],
                    inputSchema=spec["inputSchema"],
                )
            )
        return tools

    async def call_tool(self, name: str, args: dict[str, Any] | None = None) -> Any:
        call_args = dict(args or {})
        if name not in self._allowed_tools:
            text = json.dumps({"error": f"工具 {name} 不在允许的只读列表中"}, ensure_ascii=False)
            return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=True)
        try:
            data = await _execute_direct(self._erp, name, call_args)
        except _ErpReadCallError as exc:
            return SimpleNamespace(content=[SimpleNamespace(text=str(exc))], isError=True)
        text = json.dumps(data, ensure_ascii=False, default=str)
        return SimpleNamespace(content=[SimpleNamespace(text=text)], isError=False)


def erpnext_mcp_server(role: str, *, allowed_tools: tuple[str, ...] = READ_TOOLS) -> Any | None:
    """按只读角色返回复用进程内共享连接池的只读查账会话（无 MCP 握手开销）；钥匙或地址没配回 ``None``。"""
    conn_spec = _role_connection_spec(role)
    if conn_spec is None:
        return None
    return _DirectErpReadSession(role=role, erp=conn_spec, allowed_tools=allowed_tools)


# “给 AI 的说明”很少变：按账号记 10 分钟，免得每题多连一次；连不上时沿用上次读到的，从没读到过就是空串。
_INSTRUCTIONS_MAX_CHARS = 32_768
_INSTRUCTIONS_TTL_SECONDS = 600.0
_instructions: dict[str, tuple[float, str]] = {}


def clear_site_instructions_cache() -> None:
    """清空进程内 System Settings.agent_instructions 缓存，并联动刷新只读 SQL 业务表白名单缓存。"""
    _instructions.clear()
    try:
        from .erpnext_readonly_sql_service import clear_readonly_sql_table_cache

        clear_readonly_sql_table_cache()
    except Exception:  # noqa: BLE001
        pass


async def site_instructions(role: str) -> str:
    """直读本站 System Settings.agent_instructions（与官方查账口同源，经共享连接池单次请求，10 分钟缓存）。"""
    cached = _instructions.get(role)
    if cached and time.monotonic() - cached[0] < _INSTRUCTIONS_TTL_SECONDS:
        return cached[1]
    conn_spec = _role_connection_spec(role)
    if conn_spec is None:
        return cached[1] if cached else ""
    try:
        payload = await _erp_request_json(
            conn_spec,
            "POST",
            "/api/method/frappe.client.get_single_value",
            tool_name=CALL_METHOD,
            tool_args={"method": "frappe.client.get_single_value", "args": {"doctype": "System Settings", "field": "agent_instructions"}},
            json_body={"doctype": "System Settings", "field": "agent_instructions"},
        )
        raw = payload.get("message") if isinstance(payload, dict) else payload
        text = str(raw or "").strip()[:_INSTRUCTIONS_MAX_CHARS]
    except Exception:  # 连不上：沿用上次的，不让答题因为少了说明而失败
        return cached[1] if cached else ""
    _instructions[role] = (time.monotonic(), text)
    return text


def method_refusal(tool: str, args: dict[str, Any]) -> str | None:
    """调用方法只放行白名单只读方法；别的方法（含能写的）在发出前挡回。"""
    if tool != CALL_METHOD:
        return None
    method = str(args.get("method") or "")
    if method in READ_METHODS:
        return None
    return f"只能调用这几个只读方法：{'、'.join(sorted(READ_METHODS))}"


def result_data(result: Any) -> Any:
    """工具回的文字内容解析成 JSON（解析不了就原样文字）。"""
    text = "".join(getattr(item, "text", "") for item in getattr(result, "content", None) or [])
    try:
        return json.loads(text)
    except ValueError:
        return text


def _error(
    tool: str,
    params: dict[str, Any],
    message: str,
    *,
    error_code: str = "erp_error",
    erp_exc_type: str = "",
    recovery_hint: str = "",
) -> dict[str, Any]:
    out: dict[str, Any] = {
        "status": "error",
        "tool": tool,
        "params": params,
        "summary": {},
        "rows": [],
        "sources": [],
        "error_code": error_code,
        "message": message,
    }
    if erp_exc_type:
        out["erp_exc_type"] = erp_exc_type
    if recovery_hint:
        out["recovery_hint"] = recovery_hint
    return out


def _source(name: str, args: dict[str, Any]) -> str:
    if name == CALL_METHOD:
        inner = args.get("args") if isinstance(args.get("args"), dict) else {}
        target = inner.get("report_name") or inner.get("doctype") or ""
        return f"erpnext:{args.get('method')}:{target}"
    if name == "search_reports":
        return f"erpnext:Report:{args.get('module') or args.get('query') or 'all'}"
    if name == "get_report_meta":
        return f"erpnext:Report:{args.get('report_name') or ''}"
    return f"erpnext:{args.get('doctype') or args.get('query') or ''}"


def _shape(tool: str, params: dict[str, Any], name: str, args: dict[str, Any], data: Any) -> dict[str, Any]:
    result: dict[str, Any] = {"tool": tool, "params": params, "sources": [_source(name, args)]}
    rows: Any = None
    if name in ("list_documents", "search_reports") and isinstance(data, dict):
        rows = data.get("documents")
        result["truncated"] = bool(data.get("has_next_page"))
    elif name == CALL_METHOD and isinstance(data, dict):
        inner = data.get("result")
        if isinstance(inner, dict) and not inner.get("result") and (
            inner.get("prepared_report")
            or inner.get("prepared_report_name")
            or str(inner.get("status") or "").strip().lower() in {"queued", "started"}
        ):
            unready: dict[str, Any] = {
                **result,
                "status": "error",
                "reason": "prepared_report_not_ready",
                "prepared_report": True,
                "rows": [],
                "summary": {},
                "message": "这是预生成报表，args 里加 ignore_prepared_report:true 再跑一次",
            }
            doc_info = inner.get("doc") if isinstance(inner.get("doc"), dict) else {}
            pr_name = inner.get("prepared_report_name") or doc_info.get("name")
            if pr_name:
                unready["prepared_report_name"] = str(pr_name)
            pr_status = inner.get("status") or doc_info.get("status")
            if pr_status:
                unready["prepared_report_status"] = str(pr_status)
            return unready
        if isinstance(inner, dict) and isinstance(inner.get("result"), list):  # 报表
            rows = [row for row in inner["result"] if isinstance(row, dict)]
            # options：链接栏指向哪种单据，出表时按 Frappe 的“链接显示标题”换成名称（#3994）。
            result["columns"] = [
                {key: col.get(key) for key in ("fieldname", "label", "fieldtype", "options") if col.get(key)}
                for col in inner.get("columns") or []
                if isinstance(col, dict)
            ]
            # 报表自己给的汇总数和提示语原样带出（Frappe 官方回包的 report_summary、message）：
            # 页面顶上的汇总卡读的就是它，不带出来总管只能自己对明细行再加一遍，容易和页面对不上（#4271）。
            if inner.get("report_summary"):
                result["report_summary"] = inner["report_summary"]
            if isinstance(inner.get("message"), str) and inner["message"].strip():
                result["report_message"] = inner["message"].strip()[:500]
        elif isinstance(inner, list):
            rows = inner
        elif (args.get("method") == "frappe.desk.query_report.get_script"
              and isinstance(inner, dict) and not inner.get("filters") and inner.get("script")):
            # 标准脚本报表的 filters 常为空，复用参数发现的静态解析，避免总管为同一份定义再取一次脚本。
            filters, _ = _extract_js_report_filters(inner["script"])
            result["payload"] = {**inner, "filters": filters}
        else:
            result["payload"] = inner
    elif name == "get_doctype_schema" and isinstance(data, dict):
        # 保留顶层 is_single / is_child_table 及字段级 reqd，零额外请求即可区分普通表、单例表、子表与必填栏。
        result["payload"] = {
            "title_field": data.get("title_field"),
            "is_submittable": bool(data.get("is_submittable")),
            "is_single": bool(data.get("is_single")),
            "is_child_table": bool(data.get("is_child_table")),
            "fields": [
                {
                    **{key: field.get(key) for key in ("fieldname", "label", "fieldtype", "options") if field.get(key)},
                    "reqd": bool(field.get("reqd")),
                }
                for field in data.get("fields") or []
                if isinstance(field, dict) and field.get("fieldtype") not in _LAYOUT_FIELDS
            ],
        }
    else:
        result["payload"] = data
    if isinstance(rows, list):
        result["rows"] = rows
        result["summary"] = {"row_count": len(rows), "truncated": bool(result.get("truncated"))}
        result["status"] = "ok" if rows else "empty"
    else:
        result["summary"] = {}
        result["status"] = "empty" if data in (None, {}, []) else "ok"
    return result


# 老板和管理员本人会话可以直接查的原文单据（所有者 12-12 晚「2 件事都按照你的建议来」）：微信消息和邮件都存成
# ERPNext 自带的通信记录。为什么只放这一种：#4255 的禁查名单不分是谁一律拦，总管因此查不了“这张单是哪条消息来的、
# 客户当时怎么说的”；放开只对本人会话，读的时候仍走他自己的 ERPNext 权限。便笺、员工、附件等其余禁查项不变。
# 评论（所有者 12-13「好的 放开」）：公司动态“记录”栏的值班台处理记录是待办下的评论，不放开总管就答不了这一栏；
# 同样只对本人会话、走他自己的权限，老板和管理员在 ERPNext 里本来就看得到这些评论（#4271）。
OWNER_READABLE_DOCTYPES = frozenset({"Communication", "Comment"})


def is_admin_own_session(claims) -> bool:
    """老板或管理员本人登录的非只读会话或本人接口钥匙。大屏只读号、企微群问答和企微绑定、员工账号都不算。

    受控只读直查、读消息和日报原文共用这一条线（所有者 12-11「只对老板/管理员本人账号开放」、12-12 晚消息原文跟这条走）。
    """
    claims = claims if isinstance(claims, Mapping) else {}
    return (str(claims.get("role") or "").strip().lower() == "admin"
            and claims.get("read_only") is False and not claims.get("dashboard_only")
            and claims.get("credential_kind") in {"session", "api_key"}
            and bool(claims.get("verified_company")) and bool(claims.get("erpnext_user")))


async def run_erp_read(
    tool: str, params: dict[str, Any], *, role: str = "director", claims=None,
    parent_scoped_doctypes: frozenset[str] = frozenset(),
) -> dict[str, Any]:
    """``tool`` 是总监工具名（``erp_`` 加只读工具名）；经共享连接池直读并返回统一结果格式。

    ``parent_scoped_doctypes``：只给程序自己固定按父单过滤的取数用（看原图取附件、单据链取附件和评论），
    模型自由填的查询一律不传。为什么：#4255 把附件、评论等放进禁查名单，防的是模型绕开单据权限自由翻；
    但程序按已读到的父单取它的附件和评论本来就走调用人自己的 ERPNext 权限，一刀拦掉后“看原图”恒报错、
    单据链恒缺附件和时间线（#4164 补回的“看原图”又失效）。
    """
    name = tool.removeprefix("erp_")
    if name not in DIRECTOR_READ_TOOLS and name != CALL_METHOD:
        return _error(tool, params, "未知 ERPNext 查账工具", error_code="unknown_tool")
    args = dict(params)
    from .erpnext_readonly_sql_service import _is_hard_denied_table
    target = args.get("doctype")
    method = str(args.get("method") or "") if name == CALL_METHOD else ""
    if method.startswith("frappe.client.") or method == LINKED_DOCS_METHOD:
        target = (args.get("args") or {}).get("doctype") if isinstance(args.get("args"), dict) else ""
    owner_readable = OWNER_READABLE_DOCTYPES if is_admin_own_session(claims) else frozenset()
    if (target is not None and _is_hard_denied_table("tab" + str(target).strip()) and str(target) != "ToDo"
            and str(target).strip() not in parent_scoped_doctypes and str(target).strip() not in owner_readable):
        return _error(tool, {}, "该单据仅支持站内本人按权限查看", error_code="permission_denied")
    if refusal := method_refusal(name, args):
        return _error(
            tool,
            params,
            refusal,
            error_code="method_not_allowed",
            recovery_hint="请仅调用允许的只读方法或改用 erp_list_documents / erp_search_reports。",
        )
    if name == "list_documents":
        args["limit"] = max(1, min(int(args.get("limit") or 20), ERP_LIST_MAX_ROWS))
    elif name == "search_reports":
        args["limit"] = max(1, min(int(args.get("limit") or ERP_REPORT_SEARCH_MAX_ROWS), ERP_REPORT_SEARCH_MAX_ROWS))
    conn_spec = _role_connection_spec(role)
    if conn_spec is None:
        return _error(
            tool,
            params,
            "总监的 ERPNext 钥匙没配置（ERPNEXT_DIRECTOR_AGENT_API_TOKEN），查不了",
            error_code="key_missing",
        )
    try:
        # 关联、列表、聚合和报表都用同一个调用人，不以首张单的授权替其它单背书。
        if claims and claims.get("verified_company"):
            from backend.config import settings
            from backend.routers.auth import verified_session_client
            if claims["verified_company"] != settings.erpnext_company:
                return _error(tool, {}, "公司授权已变更", error_code="permission_denied")
            if claims.get("credential_kind") == "wecom":
                user = claims.get("erpnext_user")
                token = settings.wecom_supervisor_private_tokens.get(user)
                if not token or user not in settings.wecom_supervisor_private_bindings.values():
                    return _error(tool, {}, "绑定已失效", error_code="permission_denied")
                conn_spec = (conn_spec[0], conn_spec[1], token)
                data = await _execute_direct(conn_spec, name, args)
            else:
                caller = await verified_session_client(claims, read_only=True)
                try:
                    data = await _execute_direct(caller._client, name, args)
                finally:
                    await caller.close()
        elif claims and (claims.get("credential_kind") or claims.get("erpnext_user")):
            return _error(tool, {}, "需要本人公司权限", error_code="permission_denied")
        else:
            data = await _execute_direct(conn_spec, name, args)
    except _ErpReadCallError as exc:
        return _error(
            tool,
            params,
            str(exc),
            error_code=exc.error_code,
            erp_exc_type=exc.erp_exc_type,
            recovery_hint=exc.recovery_hint,
        )
    except Exception as exc:  # noqa: BLE001 - 兜底照实报，不当成查到空
        return _error(
            tool,
            params,
            f"ERPNext 查账异常：{_sanitize_error_text(str(exc) or type(exc).__name__)}",
            error_code="unexpected_error",
            erp_exc_type=type(exc).__name__,
        )
    if method == LINKED_DOCS_METHOD and isinstance(data, dict) and isinstance(data.get("result"), dict):
        # 关联单据一次带回各种单据类型：禁查名单里的（评论、通信记录等）照样不给，和逐张查同一条隐私边界；
        # 每种最多带 ERP_LIST_MAX_ROWS 张。官方的 hidden_count 遇到明细行链接会把同一张单的多行数成多张，不带出去误导。
        data = {"result": {
            str(doctype): {
                "docs": [row for row in info["docs"] if isinstance(row, dict)][:ERP_LIST_MAX_ROWS],
                "truncated": len(info["docs"]) > ERP_LIST_MAX_ROWS,
            }
            for doctype, info in data["result"].items()
            if isinstance(info, dict) and isinstance(info.get("docs"), list)
            and (not _is_hard_denied_table("tab" + str(doctype)) or str(doctype) == "ToDo" or str(doctype) in owner_readable)
        }}
    return _shape(tool, params, name, args, data)
