"""Thin Agno v3 Team + Official AG-UI backend for the generic enterprise supervisor team.

基于国际成熟商用免费开源件组装（零手写编排循环、零手写 SSE 帧拼接、零 LiteLLM、零额外容器）：
- **Agno v3 (`Apache-2.0`)**：原生 ``Team(members=[])`` 按需加载技能、
  45+ 原生多厂家模型驱动、``AsyncSqliteDb`` 按登录人持久化唯一主窗口会话、``arun(..., background=True)`` 后台长任务；
- **官方 AG-UI (`ag-ui-protocol`, `MIT`)**：复用 ``agno.os.interfaces.agui.router.run_entity`` 与 ``EventEncoder``，
  受控改账预演通过 ``CustomEvent(name="bizhub_confirm_card", value=action_envelope)`` 直出 ``DirectorConfirmCard`` 载荷；
- **强安全防线**：仅挂载 6 个只读 ERPNext 工具、隔离只读精确计算器（``readonly_compute``）与 ``preview_business_edit_card``（显式拦截只读账号与无权限账号），永不静默写账。
"""

from __future__ import annotations

import asyncio
import base64
import hashlib
from contextlib import aclosing
from dataclasses import dataclass, field
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import time
from typing import Any, AsyncIterator, Awaitable, Callable, Mapping, Sequence
from urllib.parse import quote
import uuid
from zoneinfo import ZoneInfo

from .bot_cluster_catalog import (
    ALLOWED_REALTIME_BOT_TOOLS,
    BOT_SKILL_NAMES,
    BotCatalog,
    BotCatalogError,
    BotSpec,
    DEFAULT_SKILLS_DIR,
    ERP_READONLY_SQL_TOOL,
    OPEN_ERP_VIEW_TOOL,
    PREVIEW_EDIT_TOOL,
    PREVIEW_THRESHOLD_TOOL,
    READ_TEAM_BOARD_TOOL,
    PREVIEW_WORK_ITEM_TOOL,
    READONLY_COMPUTE_TOOL,
    READONLY_ERP_TOOLS,
    READ_VIEW_DATA_TOOL,
    SHOW_ERP_ATTACHMENTS_TOOL,
    SHOW_RESULT_CARDS_TOOL,
    TRACE_DOCUMENT_CHAIN_TOOL,
    compose_bot_instructions,
    load_bot_catalog,
    load_site_readonly_context,
)

logger = logging.getLogger(__name__)

TEAM_ID = "bizhub-supervisor-team"
CONFIRM_MAX_PATCH_FIELDS = 20
CONFIRM_QUOTE_MAX = 1000
# 确认卡上出卡助手写的一句“建议批不批、为什么”的上限：只给本人看，确认时不回传、不参与执行判定（总蓝图第一期，事项 #419）。
CONFIRM_ADVICE_MAX = 120


def _card_advice(advice: Any) -> dict[str, str]:
    """出卡助手给的一句建议与理由：去首尾空白、截到上限；没写就不放这一栏。"""
    text = " ".join(str(advice or "").split())[:CONFIRM_ADVICE_MAX]
    return {"advice": text} if text else {}
DEFAULT_HISTORY_RUNS = 12
SUPERVISOR_TIMEZONE = "Asia/Shanghai"
SUPERVISOR_DATETIME_FORMAT = "%Y-%m-%d %H:%M:%S (%A, UTC+8)"
LEADER_TOOL_CALL_LIMIT = 18
READONLY_AGENT_TOOL_CALL_LIMIT = 10
MAX_HISTORY_TOOL_CALLS = 4
MAX_SAME_REPORT_CALLS_PER_TURN = 4
TEAM_MAX_ITERATIONS = 6
PAST_SESSIONS_SEARCH_LIMIT = 5
# Agno 连历史工具结果一起计数。为追问预留历史额度，本轮前 7 条无需压缩，也不向网关请求计数。
TOOL_COMPRESSION_RESULT_LIMIT = MAX_HISTORY_TOOL_CALLS + 8
MAX_TOOL_CONTEXT_JSON_BYTES = 24 * 1024
MAX_TOOL_CONTEXT_PREVIEW_ROWS = 50
SESSION_SUMMARY_LAST_N_RUNS = 6
TOOL_COMPRESSION_INSTRUCTIONS = (
    "你是只读查账工具结果压缩器，只在工具返回结果过长时提炼要点供总管继续推理：\n"
    "1. 必须原样保留 result_index、单据类型、筛选口径、总条数、关键单号及状态摘要，"
    "方便后续调用 readonly_compute(input_result_indexes_json=...) 读取原始未截断行做精确计算；\n"
    "2. 仅压缩冗长明细列表，严禁篡改、四舍五入或编造任何金额、数量、日期与单号；\n"
    "3. 用简洁中文列出要点。"
)
SESSION_SUMMARY_PROMPT_ZH = (
    "请用简洁中文总结这段企业管理对话，供后续跨轮或跨窗口快速衔接上下文：\n"
    "- 只归纳讨论主题、涉及的业务对象与时间范围，以及待跟进事项；\n"
    "- 严禁编造或推测未在对话中核实过的金额、数量、单号或业务口径；\n"
    "- 保持精炼客观。"
)
MAX_CHAIN_DOCS = 25
MAX_CHAIN_ATTACHMENTS = 30
MAX_CHAIN_TIMELINE = 20
_SAFE_USER_RE = re.compile(r"[^A-Za-z0-9._@-]+")
_SAFE_DOCTYPE_RE = re.compile(r"^[A-Za-z0-9 _-]{1,80}$")
_SAFE_INT_RE = re.compile(r"^-?\d+$")
_SAFE_DATE_RE = re.compile(r"^\d{4}-(0[1-9]|1[0-2])-(0[1-9]|[12]\d|3[01])$")
_SAFE_YEAR_MONTH_RE = re.compile(r"^(\d{4})-(0?[1-9]|1[0-2])$")
_SAFE_SHORT_MONTH_RE = re.compile(r"^(0?[1-9]|1[0-2])$")
_TABLE_FILTER_OPS = frozenset({"eq", "contains", "gte", "lte"})
_TABLE_SORT_DIRS = frozenset({"asc", "desc"})
_HTML_TAG_RE = re.compile(r"<[^>]+>")
_ADDITIONAL_CONTEXT_BLOCK_RE = re.compile(r"\s*<additional context>[\s\S]*?</additional context>\s*", re.IGNORECASE)
# 标准 ERPNext 单据上下游关系与摘要栏位（100% 通用底座，零客户硬编码）。
_UPSTREAM_LINK_FIELDS: Mapping[str, str] = {
    "sales_order": "Sales Order",
    "against_sales_order": "Sales Order",
    "delivery_note": "Delivery Note",
    "sales_invoice": "Sales Invoice",
    "against_sales_invoice": "Sales Invoice",
    "purchase_order": "Purchase Order",
    "purchase_receipt": "Purchase Receipt",
    "purchase_invoice": "Purchase Invoice",
    "against_purchase_invoice": "Purchase Invoice",
    "work_order": "Work Order",
    "material_request": "Material Request",
    "stock_entry": "Stock Entry",
    "payment_entry": "Payment Entry",
}
_DOCTYPE_SUMMARY_FIELDS: Mapping[str, tuple[str, ...]] = {
    "Sales Order": ("name", "transaction_date", "customer", "grand_total", "status", "docstatus"),
    "Delivery Note": ("name", "posting_date", "customer", "grand_total", "status", "docstatus"),
    "Sales Invoice": ("name", "posting_date", "customer", "grand_total", "outstanding_amount", "status", "docstatus"),
    "Purchase Order": ("name", "transaction_date", "supplier", "grand_total", "status", "docstatus"),
    "Purchase Receipt": ("name", "posting_date", "supplier", "grand_total", "status", "docstatus"),
    "Purchase Invoice": ("name", "posting_date", "supplier", "grand_total", "outstanding_amount", "status", "docstatus"),
    "Payment Entry": ("name", "posting_date", "party_type", "party", "paid_amount", "status", "docstatus"),
    "Stock Entry": ("name", "posting_date", "stock_entry_type", "total_outgoing_value", "total_incoming_value", "docstatus"),
    "Work Order": ("name", "production_item", "qty", "produced_qty", "status", "docstatus"),
    "Material Request": ("name", "transaction_date", "material_request_type", "status", "docstatus"),
    "Journal Entry": ("name", "posting_date", "voucher_type", "total_debit", "docstatus"),
}

PROVIDER_DEFAULT_BASE_URLS: Mapping[str, str] = {
    "deepseek": "https://api.deepseek.com/v1",
    "kimi": "https://api.moonshot.cn/v1",
    "moonshot": "https://api.moonshot.cn/v1",
    "dashscope": "https://dashscope.aliyuncs.com/compatible-mode/v1",
    "hunyuan": "https://api.hunyuan.cloud.tencent.com/v1",
    "openai": "https://api.openai.com/v1",
}


class BotRuntimeConfigError(ValueError):
    """Raised when no valid model provider configuration is available."""


@dataclass(frozen=True)
class BotModelConfig:
    provider: str
    model: str
    base_url: str
    api_key: str = field(repr=False)
    temperature: float | None = None
    timeout_seconds: float = 60.0
    reasoning_effort: str | None = None
    model_api: str = "chat_completions"

    def __post_init__(self) -> None:
        for label, val in (("provider", self.provider), ("model", self.model), ("base_url", self.base_url), ("api_key", self.api_key)):
            if not str(val or "").strip():
                raise BotRuntimeConfigError(f"{label} 不能为空")


@dataclass
class BotTurnContext:
    """Per-turn execution context closed over by Agno tool callables (never serialized to SQLite)."""

    db: Any = None
    claims: Mapping[str, Any] = field(default_factory=dict)
    user_message: str = ""
    confirm_cards: list[dict[str, Any]] = field(default_factory=list)
    ui_actions: list[dict[str, Any]] = field(default_factory=list)
    tool_calls: list[dict[str, Any]] = field(default_factory=list)
    erp_results: list[dict[str, Any]] = field(default_factory=list)
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None
    readonly_sql_fn: Callable[[str], Awaitable[dict[str, Any]]] | None = None
    table_display_fn: Callable[[Mapping[str, Any]], Awaitable[dict[str, Any] | None]] | None = None
    readonly_compute_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None
    preview_edit_fn: Callable[..., Awaitable[Any]] | None = None
    preview_create_fn: Callable[..., Awaitable[Any]] | None = None
    preview_work_item_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None
    read_work_queue_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None
    write_permissions_fn: Callable[[str], tuple[str, ...]] | None = None
    dataset_specs_fn: Callable[[], Mapping[str, Any]] | None = None
    views_loader_fn: Callable[[Mapping[str, Any]], list[dict[str, Any]]] | None = None
    column_dict_loader_fn: Callable[[], Mapping[str, Any] | None] | None = None
    preview_threshold_impact_fn: Callable[..., Awaitable[dict[str, Any]]] | None = None
    threshold_impacts: dict[str, str] = field(default_factory=dict)
    report_run_counts: dict[str, int] = field(default_factory=dict)
    report_locks: dict[str, asyncio.Lock] = field(default_factory=dict)
    report_meta: dict[str, dict[str, Any]] = field(default_factory=dict)
    report_options: dict[str, dict[str, list[str]]] = field(default_factory=dict)
    seen_report_filters: set[str] = field(default_factory=set)
    seen_readonly_calls: dict[str, dict[str, Any]] = field(default_factory=dict)
    consecutive_tool_errors: dict[str, int] = field(default_factory=dict)
    # 只读结果卡（批 C）：网页声明了卡片能力才给工具；点名的卡先放候选，本轮正常跑完才发。
    client_caps: frozenset[str] = frozenset()
    compute_results: list[dict[str, Any]] = field(default_factory=list)
    staged_cards: list[dict[str, Any]] = field(default_factory=list)
    run_completed: bool = False
    # 第二期：出卡时带了一句话结论且卡片合格，本轮就收尾（工具 post_hook 置停）；结论对不上卡片时先退回一次。
    final_answer: str = ""
    answer_retried: bool = False
    # 团队后置钩子算好的、本轮要发也要落库的同一份卡片（同一个 card_id）。
    published_cards: list[dict[str, Any]] = field(default_factory=list)


def resolve_user_id(claims: Mapping[str, Any]) -> str:
    raw = str(claims.get("erpnext_user") or claims.get("account_name") or claims.get("sub") or "anonymous").strip()
    return _SAFE_USER_RE.sub("_", raw)[:96] or "anonymous"


def default_session_id(user_id: str) -> str:
    clean = _SAFE_USER_RE.sub("_", str(user_id or "anonymous").strip())[:96] or "anonymous"
    return f"user:{clean}:main"


def resolve_session_id(
    user_id: str,
    *,
    requested_thread_id: str | None = None,
    session_window: str | None = None,
) -> str:
    """将请求会话严格绑定在当前登录人 ``user:<user_id>:<window>`` 命名空间下。

    默认返回 ``user:<user_id>:main``（兼容单窗口浏览器与随机 UUID ``HttpAgent``）；
    当调用方显式指定同账号窗口号（``session_window`` 或 ``user:<user_id>:<suffix>``）时开启新窗口会话，
    同时严格拦截任何指向其他账号的 ``user:<other>:*`` 越权 thread_id。
    """
    clean_user = _SAFE_USER_RE.sub("_", str(user_id or "anonymous").strip())[:96] or "anonymous"
    prefix = f"user:{clean_user}:"
    raw_window = str(session_window or "").strip()
    if raw_window and raw_window not in {"main", "default"}:
        suffix = _SAFE_USER_RE.sub("_", raw_window)[:64].strip("._-")
        return f"{prefix}{suffix or 'main'}"
    raw_thread = str(requested_thread_id or "").strip()
    if raw_thread.startswith(prefix):
        suffix = _SAFE_USER_RE.sub("_", raw_thread[len(prefix):].strip())[:64].strip("._-")
        return f"{prefix}{suffix or 'main'}"
    return f"{prefix}main"


def default_team_db_file() -> Path:
    from backend.config import settings

    if deploy_root := str(settings.deploy_root or "").strip():
        target = Path(deploy_root) / "data" / "supervisor_team.db"
    else:
        target = Path("./data/supervisor_team.db").resolve()
    target.parent.mkdir(parents=True, exist_ok=True)
    return target


_SHARED_TEAM_DBS: dict[str, Any] = {}


def open_team_db(db_file: str | Path | None = None, *, shared: bool = True) -> Any:
    from agno.db.sqlite import AsyncSqliteDb

    path = Path(db_file).resolve() if db_file is not None else default_team_db_file()
    path.parent.mkdir(parents=True, exist_ok=True)
    key = str(path)
    if shared:
        if key not in _SHARED_TEAM_DBS:
            _SHARED_TEAM_DBS[key] = AsyncSqliteDb(db_file=key)
        return _SHARED_TEAM_DBS[key]
    return AsyncSqliteDb(db_file=key)


def resolve_model_config(
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    reasoning_effort: str | None = None,
) -> BotModelConfig:
    """Resolve a hot-swappable model configuration from explicit overrides or existing settings."""
    from backend.config import settings

    req_provider = str(provider or "").strip().lower()
    exp_model, exp_base, exp_key = str(model or "").strip(), str(base_url or "").strip(), str(api_key or "").strip()
    effort = str(reasoning_effort or "").strip().lower() or None
    if exp_key and exp_model:
        prov = req_provider or "openai"
        return BotModelConfig(
            provider=prov,
            model=exp_model,
            base_url=exp_base or PROVIDER_DEFAULT_BASE_URLS.get(prov, ""),
            api_key=exp_key,
            reasoning_effort=effort,
        )

    candidates = [
        ("deepseek", exp_model or str(settings.supervisor_deepseek_model or "deepseek-chat").strip(),
         exp_base or str(settings.deepseek_base_url or PROVIDER_DEFAULT_BASE_URLS["deepseek"]).strip(),
         exp_key or str(settings.deepseek_api_key or "").strip(), "chat_completions"),
        ("kimi", exp_model or "kimi-k2-0905-preview",
         exp_base or str(settings.kimi_code_base_url or PROVIDER_DEFAULT_BASE_URLS["kimi"]).strip(),
         exp_key or str(settings.kimi_code_api_key or "").strip(), "chat_completions"),
        ("dashscope", exp_model or "qwen-plus",
         exp_base or str(settings.dashscope_base_url or PROVIDER_DEFAULT_BASE_URLS["dashscope"]).strip(),
         exp_key or str(settings.dashscope_api_key or "").strip(), "chat_completions"),
        ("us_gateway", exp_model or str(settings.agent_model or "").strip(),
         exp_base or str(settings.supervisor_cliproxy_base_url or "").strip(),
         exp_key or str(settings.supervisor_cliproxy_api_key or "").strip(), "responses"),
    ]
    if req_provider:
        alias = "kimi" if req_provider == "moonshot" else "us_gateway" if req_provider in {"gateway", "gemini"} else req_provider
        for prov, mdl, url, key, api_kind in candidates:
            if prov == alias:
                if not (mdl and url and key):
                    raise BotRuntimeConfigError(f"模型渠道 {req_provider} 未配置完整的地址或密钥")
                return BotModelConfig(
                    provider=req_provider, model=mdl, base_url=url, api_key=key, reasoning_effort=effort, model_api=api_kind,
                )
        raise BotRuntimeConfigError(f"模型渠道 {req_provider} 缺少密钥或模型名")

    for prov, mdl, url, key, api_kind in candidates:
        if mdl and url and key:
            return BotModelConfig(
                provider=prov, model=mdl, base_url=url, api_key=key, reasoning_effort=effort, model_api=api_kind,
            )
    raise BotRuntimeConfigError("尚未配置任何可用的大模型 API Key，请先在系统设置中填写任一厂家密钥")


def _routed_model_config(model_id: str | None, effort: str | None) -> BotModelConfig | None:
    """设备间登记的一个模型怎么发：渠道地址和钥匙只从服务端配置取，思考档落到这个模型有的那一档。"""
    from backend.config import settings
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    clean_id = str(model_id or "").strip()
    if not clean_id:
        return None
    target = routing.route_target(
        clean_id,
        gateway_base_url=str(settings.supervisor_cliproxy_base_url or "").strip(),
        gateway_api_key=str(settings.supervisor_cliproxy_api_key or "").strip(),
    )
    if not (target.model and target.base_url and target.api_key):
        return None
    return BotModelConfig(
        provider=target.channel_id,
        model=target.model,
        base_url=target.base_url,
        api_key=target.api_key,
        reasoning_effort=routing.effort_for(target.model, effort),
        model_api=target.model_api,
    )


# ---------------------------------------------------------------- 老板、管理员本人换模型（12-13 拍板）
# 所有者原话见 owner-decisions 第十一节“总管聊天框支持切换模型与思考档”：只给老板和管理员本人，
# 前端只传设备间选项编号和这个模型合法的思考档，不传模型名、地址、钥匙；从下一问生效，不突破按量每天 5 美元上限。
# 为什么不放给别人：只读号、电视号、录单员换模型等于绕开设备间主备和花费上限（#4164 防线）。
# 按量付费的型号不进可选单：它只做主通道报错时的应急兜底，受每天上限管，不能当主力随手点。


def can_switch_supervisor_model(claims: Mapping[str, Any]) -> bool:
    """老板或管理员本人登录会话才能换：所有者角色、能写、本人会话（不是接口钥匙），也不是大屏账号。"""
    return (claims.get("role") == "admin" and claims.get("read_only") is False
            and claims.get("credential_kind") == "session" and not claims.get("dashboard_only"))


def _switch_option_id(model_id: str) -> str:
    # 选项编号是型号的摘要，不把型号原文交给页面往回传；服务端按白名单反查。
    return "m" + hashlib.sha256(model_id.encode("utf-8")).hexdigest()[:10]


def _switchable_supervisor_models() -> list[Any]:
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    route = routing.effective_route("supervisor")
    candidates = list(routing.available_models("supervisor"))
    primary = str(route.get("primary_model") or "").strip()
    if primary and all(model.model_id != primary for model in candidates):
        candidates.append(routing.model_spec(primary))
    return [model for model in candidates
            if not model.per_use and not routing.is_retired(model.model_id)
            and routing.channel_configured(model.channel_id)]


def supervisor_switch_options() -> dict[str, Any]:
    """设备间登记、渠道已配好钥匙、能调查账工具的模型，每个带它自己合法的思考档。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    route = routing.effective_route("supervisor")
    route_effort = str(route.get("reasoning_effort") or "").strip().lower() or None
    primary = str(route.get("primary_model") or "").strip()
    options = []
    for model in _switchable_supervisor_models():
        channel = routing.CHANNEL_BY_ID.get(model.channel_id)
        options.append({
            "option_id": _switch_option_id(model.model_id),
            "label": model.label,
            "channel_label": channel.label if channel else "",
            "efforts": routing.effort_options_for(model),
            "default_effort": routing.effort_for(model.model_id, route_effort) or "",
        })
    default_effort = (routing.effort_for(primary, route_effort) or "") if primary else ""
    return {
        "default": {
            "option_id": _switch_option_id(primary) if primary else "",
            "label": routing.model_spec(primary).label if primary else "",
            "effort": default_effort,
            "effort_label": routing.effort_label_zh(default_effort),
        },
        "options": options,
    }


class ModelChoiceRejected(ValueError):
    """页面传来的选项编号或思考档不在白名单里。"""


def resolve_supervisor_model_choice(option_id: Any, reasoning_effort: Any) -> tuple[str, str]:
    """把页面传来的（选项编号, 思考档）按白名单换成（型号, 思考档）；不认识的一律拒，不就近替换。"""
    clean_option = str(option_id or "").strip()
    clean_effort = str(reasoning_effort or "").strip().lower()
    for model in _switchable_supervisor_models():
        if _switch_option_id(model.model_id) != clean_option:
            continue
        if model.efforts and clean_effort not in model.efforts:
            raise ModelChoiceRejected(f"{model.label} 没有这一档思考")
        if not model.efforts and clean_effort:
            raise ModelChoiceRejected(f"{model.label} 不分思考档")
        return model.model_id, clean_effort
    raise ModelChoiceRejected("这个模型不在设备间可选范围里")


def resolve_bot_route_configs(
    bot_id: str,
    *,
    provider: str | None = None,
    model: str | None = None,
    base_url: str | None = None,
    api_key: str | None = None,
    reasoning_effort: str | None = None,
) -> tuple[BotModelConfig, BotModelConfig | None]:
    """按设备间 ``agent_model_routing`` 解析岗位的主备模型与思考等级；显式传入覆盖参数时优先走覆盖。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    if any(str(val or "").strip() for val in (provider, model, base_url, api_key)):
        return resolve_model_config(
            provider=provider,
            model=model,
            base_url=base_url,
            api_key=api_key,
            reasoning_effort=reasoning_effort,
        ), None

    if bot_id in routing.AGENT_ROUTE_BY_ID:
        route = routing.effective_route(bot_id)
        effort = str(reasoning_effort or route.get("reasoning_effort") or "").strip().lower() or None
        primary_cfg = _routed_model_config(route.get("primary_model"), effort)
        fallback_cfg = _routed_model_config(route.get("fallback_model"), effort)
        if primary_cfg is not None:
            return primary_cfg, fallback_cfg
        if fallback_cfg is not None:
            return fallback_cfg, None

    return resolve_model_config(reasoning_effort=reasoning_effort), None


def build_agno_model(config: BotModelConfig, *, session_key: str = "") -> Any:
    """Instantiate an Agno native model driver (zero LiteLLM) with channel-matched reasoning effort."""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    prov = config.provider.lower()
    kwargs: dict[str, Any] = {
        "id": config.model,
        "api_key": config.api_key,
        "base_url": config.base_url,
        "timeout": config.timeout_seconds,
    }
    if config.temperature is not None:
        kwargs["temperature"] = config.temperature
    raw_effort = str(config.reasoning_effort or "").strip().lower() or None
    effort = routing.effort_for(config.model, raw_effort) if raw_effort else None

    if config.model_api == "responses" or prov in {"us_gateway", "gemini", "gateway"}:
        from agno.models.openai import OpenAIResponses

        resp_kwargs: dict[str, Any] = {**kwargs, "store": False, "use_previous_response_id": False}
        if effort:
            resp_kwargs["reasoning_effort"] = effort
        if session_key:
            # 照读单做法（heavy_agent_admission_service.production_sdk_model_binding，#3767）带网关会话粘连头。
            # 为什么：网关有 2 个上游账号，只按 session_id 头粘账号，缓存在账号上；网页总管原先没带，
            # 每问那 1.1 万词元的说明书首轮几乎不中（12-13 第零期实测首轮只中 0～1,536）。只管走哪个账号，
            # 请求仍不存档（store=False）、不接上一次回答，每次带全量上下文，不会串到别人的对话。
            resp_kwargs["extra_headers"] = {"session_id": session_key}
            resp_kwargs["extra_body"] = {"prompt_cache_key": session_key}
        return OpenAIResponses(**resp_kwargs)
    if prov == "deepseek":
        from agno.models.deepseek import DeepSeek

        ds_kwargs = dict(kwargs)
        # DeepSeek V4 官方四档（已实测 HTTP 200）：none 关思考（thinking.disabled），low/high/max 开思考并传对应档位。
        if effort == "none":
            ds_kwargs["use_thinking"] = False
        elif effort in {"low", "high", "max"}:
            ds_kwargs["use_thinking"] = True
            ds_kwargs["reasoning_effort"] = effort
        return DeepSeek(**ds_kwargs)
    if prov in {"kimi", "moonshot"}:
        from agno.models.moonshot import MoonShot

        ms_kwargs = dict(kwargs)
        # Kimi K3 / K3.1 Pro 原生常开思考（k3.1-pro 传 thinking.disabled 会报 HTTP 400），直接传官方 reasoning_effort。
        if effort in {"low", "high", "max"}:
            ms_kwargs["reasoning_effort"] = effort
        return MoonShot(**ms_kwargs)
    if prov in {"dashscope", "qwen"}:
        from agno.models.dashscope import DashScope

        return DashScope(**kwargs)
    if prov == "openai" and config.base_url.rstrip("/") == PROVIDER_DEFAULT_BASE_URLS["openai"]:
        from agno.models.openai import OpenAIChat

        if effort:
            kwargs["reasoning_effort"] = effort
        return OpenAIChat(**kwargs)
    from agno.models.openai import OpenAILike

    if effort:
        kwargs["reasoning_effort"] = effort
    return OpenAILike(**kwargs)


def _retryable_agno_failure(exc: BaseException) -> bool:
    """判断 Agno 模型调用异常是否属于可切换备用模型重发的通道故障。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    if routing._retryable_model_failure(exc) or routing.is_timeout_failure(exc):
        return True
    try:
        from agno.exceptions import ModelProviderError
    except ImportError:  # pragma: no cover
        return False
    if isinstance(exc, ModelProviderError):
        status = getattr(exc, "status_code", None)
        if status is None or int(status) in {401, 403, 408, 429} or int(status) >= 500:
            return True
        text = str(exc).lower()
        return any(token in text for token in ("timeout", "timed out", "overloaded", "rate limit", "connection", "502", "503", "504"))
    return False


def _extract_usage_tokens(obj: Any) -> tuple[int, int]:
    if obj is None:
        return 0, 0
    return int(getattr(obj, "input_tokens", 0) or 0), int(getattr(obj, "output_tokens", 0) or 0)


# ---------------------------------------------------------------- 换厂商时的思考内容
# 为什么：同一条对话前面是甲模型答的、这一问换成乙模型（老板手动换，或主通道报错转备用），Agno 会把前面每条回答
# 连同甲的私有思考原样拼回去（Agno 3.3.2／3.3.3 源码同样）：
# - 网关 GPT／Gemini（Responses 接口）会重放 provider_data.reasoning_output，那是甲模型、甲上游账号加密的思考项，别的型号解不开；
# - DeepSeek、Kimi 会重放 reasoning_content；而 DeepSeek 带工具的请求要求每条历史回答都带 reasoning_content，
#   缺了报 HTTP 400（官方 https://api-docs.deepseek.com/zh-cn/guides/thinking_mode ），Kimi K3 也要求原样回传。
# 所以每条回答记下是哪个型号写的；发给乙之前，别家写的回答只留正文、工具调用和工具结果，思考换成空串（不缺字段、不串别家思考），
# 加密思考项去掉。只在这一次请求里换，发完换回原样，库里存的历史不动，换回甲时甲自己的思考照样完整。
_MODEL_STAMP = "bizhub_model"


def _reasoning_owner_channel(message: Any) -> str | None:
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    data = message.provider_data or {}
    stamped = str(data.get(_MODEL_STAMP) or "").strip()
    if stamped:
        return routing.channel_of(stamped)
    # 本改动之前存下的回答没记型号：带 Responses 回执号或加密思考项的一定是网关写的，其余认不出，照旧不动。
    if "reasoning_output" in data or "response_id" in data:
        return "us_gateway"
    return None


def _scrub_foreign_reasoning(messages: Any, target_model_id: str) -> list[tuple[int, Any]]:
    """按发给哪个型号，把别家写的回答里的私有思考临时换掉；返回（位置, 原消息）供发完换回。"""
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    if not isinstance(messages, list) or not target_model_id:
        return []
    target_channel = routing.channel_of(target_model_id)
    via_responses = target_channel in routing.GATEWAY_CHANNELS
    swapped: list[tuple[int, Any]] = []
    for index, message in enumerate(messages):
        if getattr(message, "role", None) != "assistant" or not hasattr(message, "model_copy"):
            continue
        data = dict(message.provider_data or {})
        stamped = str(data.get(_MODEL_STAMP) or "").strip()
        owner_channel = _reasoning_owner_channel(message)
        if owner_channel is None:
            continue
        if via_responses:
            # 加密思考项只认写它的那个型号（同一上游账号）：换了型号就不带。
            same = stamped == target_model_id if stamped else False
            if same or "reasoning_output" not in data:
                continue
            data.pop("reasoning_output", None)
            update = {"provider_data": data}
        else:
            # DeepSeek、Kimi 同家不同型号的思考是同一种明文，照旧带；别家写的换成空串（字段要在，内容不串）。
            if owner_channel == target_channel:
                continue
            data.pop("reasoning_output", None)
            update = {"provider_data": data, "reasoning_content": "", "redacted_reasoning_content": None}
        swapped.append((index, message))
        messages[index] = message.model_copy(update=update)
    return swapped


def _restore_messages(messages: Any, swapped: list[tuple[int, Any]]) -> None:
    for index, original in swapped:
        if isinstance(messages, list) and index < len(messages):
            messages[index] = original


def _stamp_new_replies(messages: Any, start: int, model_id: str) -> None:
    """这一次新写出的回答记下型号（存在 provider_data 里随历史落库，各家接口都不把它发出去）。"""
    if not isinstance(messages, list):
        return
    for message in messages[start:]:
        if getattr(message, "role", None) != "assistant":
            continue
        data = dict(getattr(message, "provider_data", None) or {})
        if data.get(_MODEL_STAMP):
            continue
        data[_MODEL_STAMP] = model_id
        message.provider_data = data


def build_routed_agno_model(
    *,
    agent_id: str,
    agent_label: str,
    primary_config: BotModelConfig,
    fallback_config: BotModelConfig | None = None,
    track_activity: bool = False,
    session_key: str = "",
) -> Any:
    """用设备间主备切换、用量记账与成员忙闲上报包裹 Agno 原生模型驱动。"""
    from copy import copy
    from agno.models.base import Model
    from agno.models.response import ModelResponse, ModelResponseEvent
    from backend.modules.platform.agent_runtime.public import agent_activity, agent_model_routing as routing

    primary_model = build_agno_model(primary_config, session_key=session_key)

    class RoutedAgnoModel(Model):
        def __init__(self) -> None:
            super().__init__(id=primary_model.id, name=primary_model.name, provider=primary_model.provider)
            self._agent_id = agent_id
            self._agent_label = agent_label
            self._primary = primary_model
            self._primary_config = primary_config
            self._fallback_config = fallback_config
            self._fallback_model: Any = None
            self._track_activity = track_activity
            self._run_recorded = False

        def __deepcopy__(self, memo: dict[int, Any]) -> Any:
            cloned = self.__class__.__new__(self.__class__)
            memo[id(self)] = cloned
            cloned.__dict__.update(self.__dict__)
            cloned._primary = copy(self._primary)
            cloned._fallback_model = None
            cloned._run_recorded = False
            return cloned

        def _get_fallback_model(self) -> Any:
            if self._fallback_model is None and self._fallback_config is not None:
                self._fallback_model = build_agno_model(self._fallback_config, session_key=session_key)
            return self._fallback_model

        def _can_fall_back(self, exc: BaseException) -> bool:
            if self._fallback_config is None:
                return False
            if not _retryable_agno_failure(exc):
                return False
            return routing.per_use_fallback_allowed(
                self._fallback_config.model,
                timed_out=routing.is_timeout_failure(exc),
            )

        def _record(
            self,
            model_id: str,
            *,
            ok: bool,
            fallback: bool,
            input_tokens: int,
            output_tokens: int,
            started: float,
        ) -> None:
            first = not self._run_recorded
            self._run_recorded = True
            routing.record_usage(
                self._agent_id,
                model_id,
                run=first,
                ok=ok,
                fallback=fallback,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                elapsed_ms=int((time.monotonic() - started) * 1000),
                ref=session_key,
            )

        def get_instructions_for_model(self, tools: Any = None) -> Any:
            return self._primary.get_instructions_for_model(tools=tools)

        def get_system_message_for_model(self, tools: Any = None) -> Any:
            return self._primary.get_system_message_for_model(tools=tools)

        def invoke(self, *args: Any, **kwargs: Any) -> Any:
            return self._primary.invoke(*args, **kwargs)

        async def ainvoke(self, *args: Any, **kwargs: Any) -> Any:
            return await self._primary.ainvoke(*args, **kwargs)

        def invoke_stream(self, *args: Any, **kwargs: Any) -> Any:
            return self._primary.invoke_stream(*args, **kwargs)

        def ainvoke_stream(self, *args: Any, **kwargs: Any) -> Any:
            return self._primary.ainvoke_stream(*args, **kwargs)

        def _parse_provider_response(self, response: Any, **kwargs: Any) -> Any:
            return self._primary._parse_provider_response(response, **kwargs)

        def _parse_provider_response_delta(self, response: Any) -> Any:
            return self._primary._parse_provider_response_delta(response)

        @staticmethod
        def _messages_of(args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            return kwargs.get("messages") if "messages" in kwargs else (args[0] if args else None)

        async def _aresponse_with(self, target_model: Any, args: tuple[Any, ...], kwargs: dict[str, Any]) -> Any:
            messages = self._messages_of(args, kwargs)
            start = len(messages) if isinstance(messages, list) else 0
            swapped = _scrub_foreign_reasoning(messages, target_model.id)
            try:
                return await target_model.aresponse(*args, **kwargs)
            finally:
                _restore_messages(messages, swapped)
                _stamp_new_replies(messages, start, target_model.id)

        async def _run_aresponse(self, *args: Any, **kwargs: Any) -> Any:
            messages = kwargs.get("messages") if "messages" in kwargs else (args[0] if args else None)
            initial_messages = list(messages) if isinstance(messages, list) else None
            run_response = kwargs.get("run_response")
            before_in, before_out = _extract_usage_tokens(getattr(run_response, "metrics", None))
            started = time.monotonic()
            try:
                response = await self._aresponse_with(self._primary, args, kwargs)
            except Exception as exc:
                self._record(self._primary.id, ok=False, fallback=False, input_tokens=0, output_tokens=0, started=started)
                if not self._can_fall_back(exc):
                    raise
                fb = self._get_fallback_model()
                if fb is None:
                    raise
                logger.warning(
                    "agno bot model fallback agent=%s primary=%s fallback=%s reason=%s",
                    self._agent_id, self._primary.id, fb.id, type(exc).__name__,
                )
                if isinstance(messages, list) and initial_messages is not None:
                    messages[:] = initial_messages
                fb_before_in, fb_before_out = _extract_usage_tokens(getattr(run_response, "metrics", None))
                fb_started = time.monotonic()
                try:
                    response = await self._aresponse_with(fb, args, kwargs)
                except Exception:
                    self._record(fb.id, ok=False, fallback=True, input_tokens=0, output_tokens=0, started=fb_started)
                    raise
                after_in, after_out = _extract_usage_tokens(getattr(run_response, "metrics", None))
                in_tok = max(0, after_in - fb_before_in)
                out_tok = max(0, after_out - fb_before_out)
                if not (in_tok or out_tok):
                    in_tok, out_tok = _extract_usage_tokens(getattr(response, "response_usage", None))
                self._record(fb.id, ok=True, fallback=True, input_tokens=in_tok, output_tokens=out_tok, started=fb_started)
                return response

            after_in, after_out = _extract_usage_tokens(getattr(run_response, "metrics", None))
            in_tok = max(0, after_in - before_in)
            out_tok = max(0, after_out - before_out)
            if not (in_tok or out_tok):
                in_tok, out_tok = _extract_usage_tokens(getattr(response, "response_usage", None))
            self._record(self._primary.id, ok=True, fallback=False, input_tokens=in_tok, output_tokens=out_tok, started=started)
            return response

        async def aresponse(self, *args: Any, **kwargs: Any) -> Any:
            if self._track_activity:
                async with agent_activity.working(self._agent_id, f"{self._agent_label}核查账目", ("读取账本", "整理结论")):
                    return await self._run_aresponse(*args, **kwargs)
            return await self._run_aresponse(*args, **kwargs)

        async def _stream_with(self, target_model: Any, *, is_fallback: bool, args: tuple[Any, ...], kwargs: dict[str, Any]) -> AsyncIterator[Any]:
            self.chinese_reasoning = routing.model_spec(target_model.id).chinese_reasoning
            req_started = time.monotonic()
            completed_seen = False
            messages = self._messages_of(args, kwargs)
            start = len(messages) if isinstance(messages, list) else 0
            swapped = _scrub_foreign_reasoning(messages, target_model.id)
            try:
                async for chunk in target_model.aresponse_stream(*args, **kwargs):
                    if isinstance(chunk, ModelResponse):
                        ev = getattr(chunk, "event", None)
                        if ev == ModelResponseEvent.model_request_started.value:
                            req_started = time.monotonic()
                        elif ev == ModelResponseEvent.model_request_completed.value:
                            completed_seen = True
                            in_tok, out_tok = _extract_usage_tokens(chunk)
                            self._record(
                                target_model.id,
                                ok=True,
                                fallback=is_fallback,
                                input_tokens=in_tok,
                                output_tokens=out_tok,
                                started=req_started,
                            )
                    yield chunk
            finally:
                _restore_messages(messages, swapped)
                _stamp_new_replies(messages, start, target_model.id)
            if not completed_seen:
                self._record(target_model.id, ok=True, fallback=is_fallback, input_tokens=0, output_tokens=0, started=req_started)

        async def _run_aresponse_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            messages = kwargs.get("messages") if "messages" in kwargs else (args[0] if args else None)
            initial_messages = list(messages) if isinstance(messages, list) else None
            emitted_output = False
            req_started = time.monotonic()
            try:
                async for chunk in self._stream_with(self._primary, is_fallback=False, args=args, kwargs=kwargs):
                    if isinstance(chunk, ModelResponse):
                        ev = getattr(chunk, "event", None)
                        if ev == ModelResponseEvent.model_request_started.value:
                            req_started = time.monotonic()
                        elif (
                            chunk.content
                            or chunk.reasoning_content
                            or ev == ModelResponseEvent.tool_call_started.value
                            or ev == ModelResponseEvent.tool_call_completed.value
                        ):
                            emitted_output = True
                    yield chunk
            except Exception as exc:
                self._record(self._primary.id, ok=False, fallback=False, input_tokens=0, output_tokens=0, started=req_started)
                if emitted_output or not self._can_fall_back(exc):
                    raise
                fb = self._get_fallback_model()
                if fb is None:
                    raise
                logger.warning(
                    "agno bot stream fallback agent=%s primary=%s fallback=%s reason=%s",
                    self._agent_id, self._primary.id, fb.id, type(exc).__name__,
                )
                if isinstance(messages, list) and initial_messages is not None:
                    messages[:] = initial_messages
                fb_started = time.monotonic()
                try:
                    async for fb_chunk in self._stream_with(fb, is_fallback=True, args=args, kwargs=kwargs):
                        yield fb_chunk
                except Exception:
                    self._record(fb.id, ok=False, fallback=True, input_tokens=0, output_tokens=0, started=fb_started)
                    raise

        async def aresponse_stream(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            if self._track_activity:
                async with agent_activity.working(self._agent_id, f"{self._agent_label}核查账目", ("读取账本", "整理结论")):
                    async for item in self._run_aresponse_stream(*args, **kwargs):
                        yield item
                return
            async for item in self._run_aresponse_stream(*args, **kwargs):
                yield item

    RoutedAgnoModel.__qualname__ = "RoutedAgnoModel"
    return RoutedAgnoModel()


def build_routed_bot_model(
    spec: BotSpec,
    *,
    model_config: BotModelConfig | None = None,
    fallback_config: BotModelConfig | None = None,
    provider: str | None = None,
    model: str | None = None,
    reasoning_effort: str | None = None,
    session_key: str = "",
) -> Any:
    """为总管按设备间主备配置构建带用量与忙闲回写的 Agno 模型。"""
    if model_config is not None:
        primary_cfg, fallback_cfg = model_config, fallback_config
    else:
        primary_cfg, fallback_cfg = resolve_bot_route_configs(
            spec.id,
            provider=provider,
            model=model,
            reasoning_effort=reasoning_effort,
        )
    return build_routed_agno_model(
        agent_id=spec.id,
        agent_label=spec.name_zh,
        primary_config=primary_cfg,
        fallback_config=fallback_cfg,
        session_key=session_key,
    )


def _parse_json_arg(raw: str, *, expected_type: type | tuple[type, ...], field_name: str) -> Any:
    text = str(raw or "").strip()
    if not text:
        default_cls = expected_type[0] if isinstance(expected_type, tuple) else expected_type
        return default_cls()
    parsed = json.loads(text)
    if not isinstance(parsed, expected_type):
        raise ValueError(f"{field_name} 类型不正确")
    return parsed


def _claims_have_permissions(claims: Mapping[str, Any], required: tuple[str, ...]) -> bool:
    # 纵深防线：只读账号标记（与 auth.py 一致）一律判为无写权限，不放行真保存点预演或确认按钮。
    if claims.get("read_only") is True or not required:
        return False
    granted = claims.get("permissions")
    if not isinstance(granted, (list, tuple, set, frozenset)):
        return False
    granted_set = {str(item).strip() for item in granted if str(item).strip()}
    return "*" in granted_set or bool(granted_set.intersection(required))


def _ordered_row_columns(result: Mapping[str, Any], rows: Sequence[Mapping[str, Any]]) -> list[str]:
    report_cols = result.get("columns")
    if isinstance(report_cols, list):
        names = [str(col["fieldname"]) for col in report_cols if isinstance(col, Mapping) and col.get("fieldname")]
        if names:
            return names
    ordered: list[str] = []
    seen: set[str] = set()
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        for key in row:
            col = str(key)
            if col not in seen:
                seen.add(col)
                ordered.append(col)
    return ordered


def can_preview_tool(claims: Mapping[str, Any], tool: str) -> bool:
    if (tool not in (claims.get("preview_tools") or ()) or claims.get("credential_kind") != "session" or not claims.get("erpnext_user")
            or not claims.get("jti") or not claims.get("verified_company")
            or claims.get("read_only") is not False or claims.get("dashboard_only")):
        return False
    if tool == PREVIEW_WORK_ITEM_TOOL:
        return _claims_have_permissions(claims, ("messages.review",))
    if tool == PREVIEW_THRESHOLD_TOOL:
        return _claims_have_permissions(claims, ("operations.write",))
    if tool == PREVIEW_EDIT_TOOL:
        from backend.modules.platform.evidence.public import business_edit_write_permissions
        return _claims_have_permissions(claims, business_edit_write_permissions("erpnext.document"))
    return False


async def can_preview_target(ctx: BotTurnContext, tool: str, doctype: str, name: str, action: str) -> bool:
    from backend.routers.auth import permits_target
    return can_preview_tool(ctx.claims, tool) and await permits_target(ctx.claims, doctype, name, action)


def _is_admin_own_session(ctx: BotTurnContext) -> bool:
    """老板或管理员本人登录的非只读会话。大屏只读号、企微群问答、员工账号都不算。

    受控只读直查、读消息和日报原文的页面来源共用这一条线（所有者 12-11「只对老板/管理员本人账号开放」、
    12-12 晚读消息原文的页面跟这条走）。
    """
    from backend.modules.platform.agent_runtime.public import is_admin_own_session

    return is_admin_own_session(ctx.claims)


# 只给老板和管理员本人会话的说明：微信消息和邮件原文怎么查。别的会话读链会直接拒绝，所以也不告诉它有这条路。
_MESSAGE_ORIGINALS_PROMPT = """## 查微信消息、邮件原文（本会话是老板或管理员本人登录，可以查）
微信消息和邮件都记在账本的通信记录（单据类型 `Communication`）里，用 `erp_list_documents` 或 `frappe.client.get_list` 按本人权限查，一次只取要看的那几条和要用的栏。
- 微信消息：`communication_medium` 是 `Chat`；`subject` 是群名，`sender_full_name` 是发的人，`communication_date` 是时间，`content` 是正文；`bizhub_read_state` 是读单状态，`bizhub_read_result` 里有消息类型和读成了哪类单。
- 邮件：`communication_medium` 是 `Email`；另看 `sender`、`recipients`、`subject`、`content`。
- 从单据找它的来源消息：单据来源栏（`bizhub_source`）里带 `msg:<消息号>` 的，对应通信记录 `bizhub_source_key` 等于 `opening:wechat_messages:<消息号>`；带 `mail:<邮件号>` 的对应 `opening:mail_messages:<邮件号>`。
- 回答时引原话要原样引，说清是谁、哪个群、什么时间发的；没查到就说没查到，不凭印象补。"""


def _can_use_readonly_sql(ctx: BotTurnContext) -> bool:
    """硬权限闸门：仅管理员本人非只读会话（且已配 ERPNEXT_READONLY_DB_URL）才挂载受控只读 SQL。"""
    if not _is_admin_own_session(ctx):
        return False
    if ctx.readonly_sql_fn is not None:
        return True
    from backend.modules.platform.agent_runtime.public import is_readonly_sql_configured

    return bool(is_readonly_sql_configured())


def _slice_display_table(display_table: Any, keep_rows: int) -> Any:
    if isinstance(display_table, Mapping):
        copied = dict(display_table)
        if isinstance(copied.get("rows"), list):
            copied["rows"] = copied["rows"][:keep_rows]
        return copied
    if isinstance(display_table, list):
        return display_table[:keep_rows]
    return display_table


def _is_upstream_truncated(out: Mapping[str, Any]) -> bool:
    """识别上游查账/SQL 自身是否已发生分页或行数/字节上限截断（与模型上下文预览裁剪严格分层）。"""
    summary = out.get("summary") if isinstance(out.get("summary"), Mapping) else {}
    return bool(
        out.get("truncated")
        or out.get("has_next_page")
        or out.get("limit_hit")
        or out.get("upstream_truncated")
        or summary.get("truncated")
        or summary.get("has_next_page")
        or summary.get("limit_hit")
    )


def _bounded_tool_json_for_context(out: Mapping[str, Any], *, max_bytes: int = MAX_TOOL_CONTEXT_JSON_BYTES) -> str:
    """发往模型上下文的工具回包硬封顶（<=24KB / <=50 行）。

    严格区分两层截断（#4217）：
    - 仅预览裁剪（upstream_truncated=False）：turn_ctx.erp_results[result_index] 保留上游完整未截断行，可直接精确计算；
    - 上游未取全（upstream_truncated=True）：上游分页或 LIMIT/字节上限已截断，内存中也仅为当前局部子集，
      包括最小回包在内一律保留上游截断标记、将 total_rows 置为 null 区分已取行数 fetched_rows，并明确禁止当成全量求和。
    """
    raw = json.dumps(out, ensure_ascii=False, default=str)
    rows = out.get("rows")
    has_many_rows = isinstance(rows, list) and len(rows) > MAX_TOOL_CONTEXT_PREVIEW_ROWS
    if len(raw.encode("utf-8")) <= max_bytes and not has_many_rows:
        return raw

    result_index = out.get("result_index")
    upstream_truncated = _is_upstream_truncated(out)
    has_next_page = bool(out.get("has_next_page"))

    if isinstance(rows, list) and rows:
        fetched_rows = len(rows)
        if upstream_truncated:
            idx_hint = (
                f"上游查询已被分页或行数上限截断（当前仅取回 {fetched_rows} 行局部数据，真实总数未知），"
                f"result_index={result_index} 中也仅存该局部子集，禁止直接求和当成全量；"
                "请继续翻页取全，或改用标准报表、分组聚合接口或受控只读 SQL 获取完整口径。"
                if result_index is not None
                else (
                    f"上游查询已被分页或行数上限截断（当前仅取回 {fetched_rows} 行局部数据，真实总数未知），"
                    "禁止直接当成全量汇总；请继续翻页取全，或改用标准报表、分组聚合接口或受控只读 SQL。"
                )
            )
        else:
            idx_hint = (
                f"完整未截断原始数据已保存在 result_index={result_index}，请直接调用 "
                f"readonly_compute(input_result_indexes_json='[{result_index}]') 精确筛选汇总，勿重复查询。"
                if result_index is not None
                else "结果过大已裁剪，请缩小筛选范围后查询。"
            )

        # 即使列定义或首行放不下，计算器仍需要真实字段名。预览裁剪不代表上游缺行。
        row_info = {
            "row_keys": list(rows[0]) if isinstance(rows[0], Mapping) else _ordered_row_columns(out, ()),
            "fetched_rows": fetched_rows,
            "total_rows": None if upstream_truncated else fetched_rows,
            "truncated_for_context": True,
            "upstream_truncated": upstream_truncated,
            "truncated": upstream_truncated,
        }
        base = {k: v for k, v in out.items() if k not in {"rows", "display_table"}}
        base.update(row_info)

        # 先尝试在 <=50 行内逐步收缩，尽量保留 display_table + rows；若单行仍超大则优先保 rows 再收缩行数。
        for include_display in (True, False):
            for keep in (MAX_TOOL_CONTEXT_PREVIEW_ROWS, 30, 20, 10, 5, 3, 1, 0):
                if keep > fetched_rows:
                    continue
                candidate = dict(base)
                candidate["preview_rows"] = keep
                candidate["rows"] = rows[:keep]
                if include_display and "display_table" in out:
                    candidate["display_table"] = _slice_display_table(out["display_table"], keep)
                candidate["context_notice"] = (
                    f"上游仅返回部分结果（本页已取 {fetched_rows} 行，总数未知），当前仅展示前 {keep} 行样本以防上下文超限；{idx_hint}"
                    if upstream_truncated
                    else f"共 {fetched_rows} 行，当前仅展示前 {keep} 行样本以防上下文超限；{idx_hint}"
                )
                encoded = json.dumps(candidate, ensure_ascii=False, default=str)
                if len(encoded.encode("utf-8")) <= max_bytes:
                    return encoded
        minimal: dict[str, Any] = {
            "status": out.get("status", "ok"),
            "tool": out.get("tool"),
            **({"result_index": result_index} if result_index is not None else {}),
            **row_info,
            "preview_rows": 0,
            **({"has_next_page": True} if has_next_page else {}),
            "context_notice": (
                f"上游仅返回部分结果（本页已取 {fetched_rows} 行，总数未知），单行或元数据过大已省略预览；{idx_hint}"
                if upstream_truncated
                else f"共 {fetched_rows} 行，单行过大已省略预览；{idx_hint}"
            ),
        }
        encoded = json.dumps(minimal, ensure_ascii=False, default=str)
        # 极宽报表的键名本身也可能超限，只保留完整的键名并标明省略。
        while minimal["row_keys"] and len(encoded.encode("utf-8")) > max_bytes:
            minimal["row_keys"] = minimal["row_keys"][:len(minimal["row_keys"]) // 2]
            minimal["row_keys_truncated"] = True
            encoded = json.dumps(minimal, ensure_ascii=False, default=str)
        return encoded

    # 非列表大载荷（如含上百明细子表行的 erp_get_document）：裁剪超长列表字段与长文本。
    if upstream_truncated:
        idx_hint = (
            f"上游查询返回已被截断，result_index={result_index} 中也仅为局部数据，禁止直接当成全量汇总；"
            "请继续分页或改用完整口径报表、分组聚合或受控只读 SQL。"
            if result_index is not None
            else "上游查询返回已被截断，仅为局部数据且总数未知，禁止直接当成全量汇总；请继续分页或改用完整口径报表、分组聚合或受控只读 SQL。"
        )
    else:
        idx_hint = (
            f"完整未截断原始数据已保存在 result_index={result_index}，请直接调用 "
            f"readonly_compute(input_result_indexes_json='[{result_index}]') 精确筛选汇总，勿重复查询。"
            if result_index is not None
            else "结果过大已裁剪，请缩小筛选范围后查询。"
        )

    trimmed = dict(out)
    payload = trimmed.get("payload")
    if isinstance(payload, Mapping):
        compact_payload: dict[str, Any] = {}
        for k, v in payload.items():
            if isinstance(v, list) and len(v) > 20:
                compact_payload[k] = v[:20]
                compact_payload[f"{k}__total_count"] = len(v)
            elif isinstance(v, str) and len(v) > 1500:
                compact_payload[k] = v[:1500] + "…"
            else:
                compact_payload[k] = v
        trimmed["payload"] = compact_payload
    trimmed["truncated_for_context"] = True
    trimmed["upstream_truncated"] = upstream_truncated
    if upstream_truncated:
        trimmed["truncated"] = True
    trimmed["context_notice"] = (
        f"上游返回已截断且单次返回体超过上下文上限 已裁剪预览；{idx_hint}"
        if upstream_truncated
        else f"单次返回体超过上下文上限 已裁剪预览；{idx_hint}"
    )
    encoded = json.dumps(trimmed, ensure_ascii=False, default=str)
    if len(encoded.encode("utf-8")) <= max_bytes:
        return encoded
    if isinstance(trimmed.get("payload"), dict):
        shrunk_payload: dict[str, Any] = {}
        for k, v in trimmed["payload"].items():
            if isinstance(v, list):
                shrunk_payload[k] = v[:3]
                shrunk_payload[f"{k}__total_count"] = trimmed["payload"].get(f"{k}__total_count", len(v))
            elif isinstance(v, str) and len(v) > 400:
                shrunk_payload[k] = v[:400] + "…"
            else:
                shrunk_payload[k] = v
        trimmed["payload"] = shrunk_payload
        encoded = json.dumps(trimmed, ensure_ascii=False, default=str)
        if len(encoded.encode("utf-8")) <= max_bytes:
            return encoded
    minimal = {
        "status": out.get("status", "ok"),
        "tool": out.get("tool"),
        **({"result_index": result_index} if result_index is not None else {}),
        "truncated_for_context": True,
        "upstream_truncated": upstream_truncated,
        **({"truncated": True} if upstream_truncated else {}),
        **({"has_next_page": True} if has_next_page else {}),
        "context_notice": (
            f"上游返回已截断且单次返回体超过上下文上限 已省略正文；{idx_hint}"
            if upstream_truncated
            else f"单次返回体超过上下文上限 已省略正文；{idx_hint}"
        ),
    }
    return json.dumps(minimal, ensure_ascii=False, default=str)


def _readonly_call_signature(tool: str, params: Mapping[str, Any]) -> str:
    return f"{tool}:{json.dumps(params, ensure_ascii=False, sort_keys=True, default=str)}"


def _readonly_error_key(tool: str, params: Mapping[str, Any]) -> str:
    if tool == "erp_call_method":
        method = str(params.get("method") or "").strip()
        if method:
            return f"{tool}:{method}"
    return tool


def _consecutive_error_recovery_hint(tool: str, params: Mapping[str, Any]) -> str:
    if tool == "erp_call_method" and str(params.get("method") or "").strip() == "frappe.desk.query_report.run":
        return "该报表已连续报错 2 次，请立即改用 erp_get_report_meta 查看真实筛选参数，或改查对应底层业务单据（erp_list_documents / frappe.client.get_list）。"
    if tool in ("erp_list_documents", "erp_count_documents") or (
        tool == "erp_call_method"
        and str(params.get("method") or "").strip() in ("frappe.client.get_list", "frappe.client.get_count")
    ):
        return "列表/统计查询已连续报错 2 次，请先调用 erp_get_doctype_schema 核对准确字段名与字段类型后再查。"
    if tool in ("erp_get_report_meta", "erp_search_reports"):
        return "报表元数据查询连续报错，请改用 erp_search_doctypes 查底层业务单据直接统计。"
    return "同一只读工具已连续报错 2 次，请修改参数或切换其他查账路径。"


def _reader_for_turn(ctx: BotTurnContext):
    if ctx.erp_read_fn is not None:
        return ctx.erp_read_fn
    from backend.modules.platform.agent_runtime.public import run_erp_read

    async def read(tool, args):
        return await run_erp_read(tool, args, claims=ctx.claims)
    return read


def _parent_scoped_reader_for_turn(ctx: BotTurnContext, doctype: str):
    """程序按已读到的父单取它的附件或评论时用，查询条件由程序写死，不接模型自由填的参数。

    为什么：共用读口对附件、评论等一律拒查（#4255，防模型绕开单据权限自由翻），程序自己的这两类取数
    也被拦，“看原图”恒报错、单据链恒缺附件和时间线。这里只对点名的这一种单据放行，仍走调用人本人权限。
    """
    if ctx.erp_read_fn is not None:
        return ctx.erp_read_fn
    from backend.modules.platform.agent_runtime.public import run_erp_read

    async def read(tool, args):
        return await run_erp_read(tool, args, claims=ctx.claims, parent_scoped_doctypes=frozenset({doctype}))
    return read


async def _erp_read_result(ctx: BotTurnContext, tool: str, params: dict[str, Any]) -> dict[str, Any]:
    read_fn = _reader_for_turn(ctx)
    # 自动查定义不占用给模型的结果编号。显式查参数复用同一份原始回包，权限和缓存只到本轮。
    if tool == "erp_get_report_meta":
        name = params["report_name"]
        if name in ctx.report_meta:
            return ctx.report_meta[name]
        result = ctx.report_meta[name] = await read_fn(tool, params)
    elif tool == "erp_call_method" and params["method"] == "frappe.desk.query_report.get_script":
        name = str(params["args"].get("report_name") or "").strip()
        result = await read_fn(tool, params)
    else:
        return await read_fn(tool, params)
    payload = result.get("payload") or {}
    if not isinstance(payload, Mapping) or not isinstance(payload.get("filters"), list):
        return result
    # 两个入口按字段补充，脚本没列出的字段不能抹掉已读到的选项。
    declared = ctx.report_options.setdefault(name, {})
    for field in payload["filters"]:
        if not isinstance(field, Mapping) or field.get("fieldtype") != "Select" or not field.get("fieldname"):
            continue
        options = field.get("options")
        if isinstance(options, str):
            options = options.replace("\r\n", "\n").split("\n")
        elif isinstance(options, list):
            options = [item.get("value") if isinstance(item, Mapping) else item for item in options]
        # 仅以报表明确列出的选项和空行为据，动态选项、无空行的下拉不猜含义。
        if isinstance(options, list) and "" in options and any(options) and all(isinstance(v, str) for v in options):
            declared.setdefault(field["fieldname"], options)
    return result


async def _report_filter_error(ctx: BotTurnContext, name: str, filters: dict[str, Any]) -> dict[str, Any] | None:
    if name not in ctx.report_options:
        await _erp_read_result(ctx, "erp_get_report_meta", {"report_name": name})
    for key, options in ctx.report_options.get(name, {}).items():
        value = filters.get(key)
        if value is not None and value not in options:
            choices = "、".join(item or "留空" for item in options)
            return {
                "status": "error", "reason": "invalid_report_filter", "report_name": name,
                "fieldname": key, "value": value, "options": options,
                "message": f"报表「{name}」的筛选项「{key}」不接受「{value}」。合法选项为{choices}，留空或不传即代表全部。",
            }
    return None


async def _invoke_erp_read(ctx: BotTurnContext, tool: str, params: dict[str, Any]) -> str:
    call_sig = _readonly_call_signature(tool, params)
    prev = ctx.seen_readonly_calls.get(call_sig)
    if prev is not None:
        if prev.get("status") != "error":
            ctx.tool_calls.append({"tool": tool, "status": "duplicate_call_reused", "sources": list(prev.get("sources") or [])})
            prev_idx = prev.get("result_index")
            idx_text = f"（result_index={prev_idx}）" if prev_idx is not None else ""
            return json.dumps(
                {
                    "status": "duplicate_call_reused",
                    "tool": tool,
                    **({"result_index": prev_idx} if prev_idx is not None else {}),
                    "message": f"本轮已用完全相同参数查得该结果{idx_text}，请直接读取上文或传给 readonly_compute，勿重复调用。",
                },
                ensure_ascii=False,
            )
        ctx.tool_calls.append({"tool": tool, "status": "duplicate_error_blocked", "sources": []})
        return json.dumps(
            {
                "status": "error",
                "reason": "duplicate_error_blocked",
                "tool": tool,
                "message": f"本轮完全相同参数已报错（{str(prev.get('message') or '')[:160]}），禁止原样重试；请修改参数或切换其他查账路径。",
                "recovery_hint": str(prev.get("recovery_hint") or _consecutive_error_recovery_hint(tool, params)),
            },
            ensure_ascii=False,
        )

    result = await _erp_read_result(ctx, tool, params)
    status = str(result.get("status") or "ok") if isinstance(result, Mapping) else "ok"
    sources = list(result.get("sources") or ["erpnext"]) if isinstance(result, Mapping) else ["erpnext"]
    ctx.tool_calls.append({"tool": tool, "status": status, "sources": sources})
    if not isinstance(result, Mapping):
        return json.dumps(result, ensure_ascii=False, default=str)

    stored: dict[str, Any] = dict(result)
    out: dict[str, Any] = dict(result)
    rows = result.get("rows")
    if tool == "erp_call_method" and params["method"] == "frappe.desk.query_report.run" and status == "ok":
        # 只算真正查到数据的结果，按预览裁剪前的行数计。预生成未就绪和随后的现场查询合算一次。
        name = params["args"].get("report_name")
        row_count = (result.get("summary") or {}).get("row_count", result.get("row_count"))
        if row_count is None:
            row_count = len(rows) if isinstance(rows, list) else 0
        if name and row_count > 0:
            ctx.report_run_counts[name] = ctx.report_run_counts.get(name, 0) + 1
    if isinstance(rows, list) and rows and all(isinstance(r, Mapping) for r in rows):
        from backend.modules.platform.operations.public import (
            FRAPPE_SKELETON_FIELDS,
            apply_table_display,
            erp_source,
            table_display,
        )

        erp_info = erp_source(tool, result, params)
        if erp_info is not None:
            columns = _ordered_row_columns(result, rows)
            display_fn = ctx.table_display_fn or table_display
            try:
                from backend.kernel.runtime.public import acting_agent

                # 权限同源防线：补查元数据、翻译和链接标题必须复用总监只读账号，严禁退回后端默认账本凭据。
                with acting_agent("director_agent"):
                    display = await display_fn({"erp": erp_info, "columns": columns, "rows": rows})
            except Exception as exc:  # noqa: BLE001  元数据翻译不可用时退回原结果，不阻断查账
                logger.warning("bot erp table display skipped: %s", type(exc).__name__)
                display = None
            if isinstance(display, Mapping) and display:
                display_table = apply_table_display(rows, display, columns=columns)
                stored["display_table"] = display_table
                out["display_table"] = display_table
            if erp_info.get("doctype") and not erp_info.get("aggregates"):
                # 结果卡整行点开单据卡用（只认本次查到的单据类型和单号，不另查）。
                stored["source_doctype"] = str(erp_info["doctype"])
        out["rows"] = [
            {k: v for k, v in row.items() if str(k) not in FRAPPE_SKELETON_FIELDS}
            for row in rows
        ]

    result_index: int | None = None
    if status != "error" and sources:
        result_index = len(ctx.erp_results) + 1
        stored["result_index"] = result_index
        out["result_index"] = result_index
        ctx.erp_results.append(stored)

    err_key = _readonly_error_key(tool, params)
    is_prepared_unready = out.get("reason") == "prepared_report_not_ready"
    if not is_prepared_unready:
        if status == "error":
            err_streak = ctx.consecutive_tool_errors.get(err_key, 0) + 1
            ctx.consecutive_tool_errors[err_key] = err_streak
            if err_streak >= 2:
                out["recovery_hint"] = _consecutive_error_recovery_hint(tool, params)
            ctx.seen_readonly_calls[call_sig] = {
                "status": "error",
                "message": str(out.get("message") or ""),
                "recovery_hint": str(out.get("recovery_hint") or ""),
                "sources": sources,
            }
        else:
            ctx.consecutive_tool_errors[err_key] = 0
            ctx.seen_readonly_calls[call_sig] = {
                "status": status,
                "result_index": result_index,
                "sources": sources,
            }
    return _bounded_tool_json_for_context(out)


async def _invoke_report_run(
    ctx: BotTurnContext, report_name: str, args: Mapping[str, Any], *, check_filters: bool = True,
) -> str:
    """总管跑报表的共用规矩：筛选核验、同筛选不重跑、同表限次、预生成没好自动现场算一次。

    调用方先拿同表锁（``ctx.report_locks``）。``erp_call_method`` 和按页面取数（``read_view_data``）都走这里，
    为什么不各写一份：这些规矩原来只在 ``erp_call_method`` 的闭包里，另一个入口直接查就会绕开限次。
    ``check_filters``：筛选核验防的是模型猜下拉值。按页面取数的筛选全部来自视图目录的登记（和页面实际传的一样），
    不是模型写的，所以那条路不核；有的报表页面在用的取值本来就没列在报表自己的下拉里，核了反而把页面在用的查法拦掉。
    """
    method = "frappe.desk.query_report.run"
    cached_args = {k: v for k, v in args.items() if k != "ignore_prepared_report"}
    cached_args["report_name"] = report_name
    filters = cached_args.get("filters")
    if isinstance(filters, str):
        try:
            filters = cached_args["filters"] = _parse_json_arg(filters, expected_type=dict, field_name="filters")
        except ValueError as exc:
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
    cached_params = {"method": method, "args": cached_args}
    cached_sig = _readonly_call_signature("erp_call_method", cached_params)
    if report_name:
        used = ctx.report_run_counts.get(report_name, 0)
        # 同筛选重复计次。只有包括输出列在内的全部参数一致，才可复用原结果。
        filter_key = _readonly_call_signature("report", {"report_name": report_name, "filters": filters or {}})
        repeated = filter_key in ctx.seen_report_filters
        if repeated:
            ctx.report_run_counts[report_name] = min(used + 1, MAX_SAME_REPORT_CALLS_PER_TURN)
            if cached_sig in ctx.seen_readonly_calls:
                return await _invoke_erp_read(ctx, "erp_call_method", cached_params)
        ctx.seen_report_filters.add(filter_key)
        if check_filters and isinstance(filters, dict) and filters:
            error = await _report_filter_error(ctx, report_name, filters)
            if error:
                ctx.tool_calls.append({"tool": "erp_call_method", "status": "guarded", "sources": [f"report:{report_name}"]})
                return json.dumps(error, ensure_ascii=False)
        if repeated:
            ctx.tool_calls.append({"tool": "erp_call_method", "status": "guarded", "sources": [f"report:{report_name}"]})
            return json.dumps({
                "status": "error", "reason": "duplicate_report_blocked",
                "message": f"本轮已用相同筛选条件请求过「{report_name}」，请更换条件或改查底层单据。",
            }, ensure_ascii=False)
        if used >= MAX_SAME_REPORT_CALLS_PER_TURN:
            ctx.tool_calls.append({"tool": "erp_call_method", "status": "guarded", "sources": [f"report:{report_name}"]})
            return json.dumps(
                {
                    "status": "error",
                    "reason": "report_loop_guard",
                    "message": (
                        f"慢报表「{report_name}」本轮已用满 {used} 次有效查询或重复请求，禁止按单个炉号/客户/货品循环重跑报表；"
                        "请改用 1 次 erp_list_documents 或 frappe.client.get_list 拉取明细再交 readonly_compute 一次算清。"
                    ),
                },
                ensure_ascii=False,
            )
    # 默认尊重 Prepared Report 缓存：先查缓存；仅当明确命中结构化 prepared_report_not_ready 时，
    # 同一轮同一报表与筛选条件自动放行至多 1 次 ignore_prepared_report=True 现场算（合算 1 次逻辑报表额度，#4198）。
    raw_out = await _invoke_erp_read(ctx, "erp_call_method", cached_params)
    try:
        parsed_out = json.loads(raw_out)
    except Exception:
        parsed_out = None
    payload = parsed_out.get("payload") if isinstance(parsed_out, Mapping) else None
    prepared_unready = isinstance(parsed_out, Mapping) and (
        parsed_out.get("reason") == "prepared_report_not_ready"
        or (parsed_out.get("prepared_report") is True and not parsed_out.get("rows"))
        or (
            isinstance(payload, Mapping)
            and not payload.get("result")
            and bool(
                payload.get("prepared_report")
                or payload.get("prepared_report_name")
                or str(payload.get("status") or "").strip().lower() in {"queued", "started"}
            )
        )
    )
    if not prepared_unready:
        return raw_out
    live_params = {"method": method, "args": {**cached_args, "ignore_prepared_report": True}}
    live_out = await _invoke_erp_read(ctx, "erp_call_method", live_params)
    live_sig = _readonly_call_signature("erp_call_method", live_params)
    if live_sig in ctx.seen_readonly_calls:
        ctx.seen_readonly_calls[cached_sig] = dict(ctx.seen_readonly_calls[live_sig])
    return live_out


async def _invoke_erp_readonly_sql(ctx: BotTurnContext, sql: str) -> str:
    """管理员专属受控只读 SQL 调用入口（复用同参防重、原始行留存与 24KB 预览封顶）。"""
    if not _can_use_readonly_sql(ctx):
        ctx.tool_calls.append({"tool": ERP_READONLY_SQL_TOOL, "status": "error", "sources": []})
        return json.dumps(
            {
                "status": "error",
                "error_code": "permission_denied",
                "tool": ERP_READONLY_SQL_TOOL,
                "message": "当前会话无权使用受控只读 SQL（仅管理员本人登录会话且站点已配置只读库时开放）。",
            },
            ensure_ascii=False,
        )

    clean_sql = str(sql or "").strip()
    params = {"sql": clean_sql}
    call_sig = _readonly_call_signature(ERP_READONLY_SQL_TOOL, params)
    prev = ctx.seen_readonly_calls.get(call_sig)
    if prev is not None:
        if prev.get("status") != "error":
            ctx.tool_calls.append({"tool": ERP_READONLY_SQL_TOOL, "status": "duplicate_call_reused", "sources": list(prev.get("sources") or [])})
            prev_idx = prev.get("result_index")
            idx_text = f"（result_index={prev_idx}）" if prev_idx is not None else ""
            return json.dumps(
                {
                    "status": "duplicate_call_reused",
                    "tool": ERP_READONLY_SQL_TOOL,
                    **({"result_index": prev_idx} if prev_idx is not None else {}),
                    "message": f"本轮已执行过完全相同的只读 SQL{idx_text}，请直接读取上文结果或传给 readonly_compute，勿重复执行。",
                },
                ensure_ascii=False,
            )
        ctx.tool_calls.append({"tool": ERP_READONLY_SQL_TOOL, "status": "duplicate_error_blocked", "sources": []})
        return json.dumps(
            {
                "status": "error",
                "reason": "duplicate_error_blocked",
                "tool": ERP_READONLY_SQL_TOOL,
                "message": f"本轮完全相同的 SQL 已报错（{str(prev.get('message') or '')[:160]}），禁止原样重试；请修正表名、列名或改用标准报表。",
                "recovery_hint": str(prev.get("recovery_hint") or "请先调用 erp_get_doctype_schema 核对表名与列名。"),
            },
            ensure_ascii=False,
        )

    sql_fn = ctx.readonly_sql_fn
    if sql_fn is None:
        from backend.modules.platform.agent_runtime.public import run_erpnext_readonly_sql

        result = await run_erpnext_readonly_sql(clean_sql, claims=ctx.claims)
    else:
        result = await sql_fn(clean_sql)
    status = str(result.get("status") or "ok") if isinstance(result, Mapping) else "ok"
    sources = list(result.get("sources") or ["erpnext:readonly_sql"]) if isinstance(result, Mapping) else ["erpnext:readonly_sql"]
    ctx.tool_calls.append({"tool": ERP_READONLY_SQL_TOOL, "status": status, "sources": sources})
    if not isinstance(result, Mapping):
        return json.dumps(result, ensure_ascii=False, default=str)

    stored: dict[str, Any] = dict(result)
    out: dict[str, Any] = dict(result)
    result_index: int | None = None
    if status != "error" and sources:
        result_index = len(ctx.erp_results) + 1
        stored["result_index"] = result_index
        out["result_index"] = result_index
        ctx.erp_results.append(stored)

    if status == "error":
        err_streak = ctx.consecutive_tool_errors.get(ERP_READONLY_SQL_TOOL, 0) + 1
        ctx.consecutive_tool_errors[ERP_READONLY_SQL_TOOL] = err_streak
        if err_streak >= 2 and not out.get("recovery_hint"):
            out["recovery_hint"] = "只读 SQL 已连续报错 2 次，请先调用 erp_get_doctype_schema 核对准确表名/字段名，或改用标准报表/列表工具。"
        ctx.seen_readonly_calls[call_sig] = {
            "status": "error",
            "message": str(out.get("message") or ""),
            "recovery_hint": str(out.get("recovery_hint") or ""),
            "sources": sources,
        }
    else:
        ctx.consecutive_tool_errors[ERP_READONLY_SQL_TOOL] = 0
        ctx.seen_readonly_calls[call_sig] = {
            "status": status,
            "result_index": result_index,
            "sources": sources,
        }
    return _bounded_tool_json_for_context(out)


async def _invoke_readonly_compute(
    ctx: BotTurnContext,
    *,
    code: str,
    input_result_indexes_json: str = "[]",
    data_json: str = "",
) -> str:
    """运行隔离只读精确计算器（复用 ``supervisor_readonly_compute_service.run_readonly_compute``）。"""
    compute_fn = ctx.readonly_compute_fn
    if compute_fn is None:
        from backend.modules.platform.agent_runtime.public import run_readonly_compute

        compute_fn = run_readonly_compute

    try:
        raw_indexes = _parse_json_arg(
            input_result_indexes_json,
            expected_type=list,
            field_name="input_result_indexes_json",
        )
    except (ValueError, json.JSONDecodeError) as exc:
        ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": READONLY_COMPUTE_TOOL, "message": str(exc)}, ensure_ascii=False)

    indexes: list[int] = []
    for item in raw_indexes:
        if isinstance(item, bool) or not isinstance(item, int) or item < 1:
            ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": "error", "sources": []})
            return json.dumps(
                {"status": "error", "tool": READONLY_COMPUTE_TOOL, "message": "input_result_indexes_json 必须是从 1 开始的整数列表"},
                ensure_ascii=False,
            )
        indexes.append(item)
    if len(indexes) > 8:
        ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": "error", "sources": []})
        return json.dumps(
            {"status": "error", "tool": READONLY_COMPUTE_TOOL, "message": "单次最多引用 8 条查账结果"},
            ensure_ascii=False,
        )

    if indexes:
        available = len(ctx.erp_results)
        out_of_range = [idx for idx in indexes if idx > available]
        if out_of_range:
            ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": "error", "sources": []})
            return json.dumps(
                {
                    "status": "error",
                    "tool": READONLY_COMPUTE_TOOL,
                    "message": f"查账结果序号 {out_of_range} 超出范围（当前可用 1..{available}）",
                },
                ensure_ascii=False,
            )
        inputs = [ctx.erp_results[idx - 1] for idx in indexes]
        result = await compute_fn(code=code, inputs=inputs, input_result_indexes=indexes)
    elif str(data_json or "").strip():
        try:
            parsed_data = json.loads(str(data_json).strip())
        except json.JSONDecodeError as exc:
            ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": "error", "sources": []})
            return json.dumps(
                {"status": "error", "tool": READONLY_COMPUTE_TOOL, "message": f"data_json 不是合法 JSON：{exc.msg}"},
                ensure_ascii=False,
            )
        result = await compute_fn(
            code=code,
            inputs=[{"sources": ["inline_data"]}],
            input_result_indexes=[],
            raw_data=parsed_data,
        )
    else:
        result = await compute_fn(code=code, inputs=[], input_result_indexes=[], raw_data=[])

    status = str(result.get("status") or "ok") if isinstance(result, Mapping) else "ok"
    sources = list(result.get("sources") or []) if isinstance(result, Mapping) else []
    ctx.tool_calls.append({"tool": READONLY_COMPUTE_TOOL, "status": status, "sources": sources})
    if (status == "ok" and isinstance(result, dict) and str(input_result_indexes_json or "").strip() not in {"", "[]"}
            and (result.get("audit") or {}).get("input_result_indexes")):
        # 输入全部来自本轮查账结果的精确计算才编号，指标卡只认这种（模型自己写进去的数字算出来的不出卡）。
        ctx.compute_results.append(dict(result))
        result = {**result, "compute_index": len(ctx.compute_results)}
    elif status == "ok" and isinstance(result, dict):
        result = {
            **result,
            "message": (
                "已完成计算，但本次未传 input_result_indexes_json 绑定查账结果序号，不能用于 show_result_cards 出指标卡；"
                '若需出卡，请传 input_result_indexes_json（如 "[1, 2]"）直接读取查账结果计算。'
            ),
        }
    return json.dumps(result, ensure_ascii=False, default=str)


def _extract_doc_summary(doctype: str, doc: Mapping[str, Any]) -> dict[str, Any]:
    fields = _DOCTYPE_SUMMARY_FIELDS.get(doctype, ("name", "posting_date", "transaction_date", "status", "docstatus"))
    row: dict[str, Any] = {"name": str(doc.get("name") or "")}
    for key in fields:
        if key in doc and doc.get(key) not in (None, ""):
            row[key] = doc.get(key)
    for fallback in ("posting_date", "transaction_date", "customer", "supplier", "party", "grand_total", "paid_amount", "outstanding_amount", "status", "docstatus"):
        if fallback not in row and doc.get(fallback) not in (None, ""):
            row[fallback] = doc.get(fallback)
    return row


def _extract_upstream_refs(doctype: str, doc: Mapping[str, Any]) -> tuple[list[tuple[str, str]], bool]:
    refs: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    self_key = (doctype, str(doc.get("name") or "").strip())
    was_truncated = False

    def _add(target_dt: Any, target_name: Any) -> None:
        dt = str(target_dt or "").strip()
        dn = str(target_name or "").strip()
        if not dt or not dn or not _SAFE_DOCTYPE_RE.fullmatch(dt) or any(ord(c) < 32 for c in dn):
            return
        pair = (dt, dn)
        if pair != self_key and pair not in seen:
            seen.add(pair)
            refs.append(pair)

    def _scan_mapping(mapping: Mapping[str, Any]) -> None:
        for field_name, target_dt in _UPSTREAM_LINK_FIELDS.items():
            if val := mapping.get(field_name):
                _add(target_dt, val)
        for self_field in ("return_against", "amended_from"):
            if val := mapping.get(self_field):
                _add(doctype, val)
        for dt_key, dn_key in (
            ("reference_doctype", "reference_name"),
            ("against_voucher_type", "against_voucher"),
            ("voucher_type", "voucher_no"),
        ):
            if mapping.get(dt_key) and mapping.get(dn_key):
                _add(mapping.get(dt_key), mapping.get(dn_key))

    _scan_mapping(doc)
    for child_key in ("items", "references", "packed_items", "accounts"):
        rows = doc.get(child_key)
        if isinstance(rows, list):
            if len(rows) > 100:
                was_truncated = True
            for child in rows[:100]:
                if isinstance(child, Mapping):
                    _scan_mapping(child)
    return refs, was_truncated


def _is_internal_noise_file(row: Mapping[str, Any]) -> bool:
    for candidate in (str(row.get("file_name") or ""), str(row.get("file_url") or "").rsplit("/", 1)[-1]):
        lowered = candidate.strip().lower()
        if lowered.startswith("legacy-") and lowered.endswith(".json"):
            return True
    return False


async def _invoke_trace_document_chain(
    ctx: BotTurnContext,
    *,
    doctype: str,
    name: str,
    max_depth: int = 2,
) -> str:
    """通用只读单据上下游与原件串查：一次有界拉齐目标单据、上下游关联单、真实附件与时间线摘要。"""
    clean_dt = str(doctype or "").strip()
    clean_name = str(name or "").strip()
    if not clean_dt or not _SAFE_DOCTYPE_RE.fullmatch(clean_dt):
        ctx.tool_calls.append({"tool": TRACE_DOCUMENT_CHAIN_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": TRACE_DOCUMENT_CHAIN_TOOL, "message": "doctype 格式不合法"}, ensure_ascii=False)
    if not clean_name or len(clean_name) > 140 or any(ord(c) < 32 for c in clean_name):
        ctx.tool_calls.append({"tool": TRACE_DOCUMENT_CHAIN_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": TRACE_DOCUMENT_CHAIN_TOOL, "message": "单据号格式不合法"}, ensure_ascii=False)
    try:
        depth = max(1, min(int(max_depth or 2), 2))
    except (TypeError, ValueError):
        depth = 2

    read_fn = _reader_for_turn(ctx)

    target_res = await read_fn("erp_get_document", {"doctype": clean_dt, "name": clean_name})
    target_doc = target_res.get("payload") if isinstance(target_res, Mapping) else None
    if not isinstance(target_res, Mapping) or target_res.get("status") == "error" or not isinstance(target_doc, Mapping):
        msg = str((target_res or {}).get("message") or f"未找到 {clean_dt} {clean_name}")
        ctx.tool_calls.append({"tool": TRACE_DOCUMENT_CHAIN_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": TRACE_DOCUMENT_CHAIN_TOOL, "message": msg}, ensure_ascii=False)

    sources: set[str] = set(str(s) for s in (target_res.get("sources") or [f"erpnext:{clean_dt}"]) if s)
    target_key = (clean_dt, clean_name)
    summaries: dict[tuple[str, str], dict[str, Any]] = {target_key: _extract_doc_summary(clean_dt, target_doc)}
    upstream_nodes: list[dict[str, Any]] = []
    downstream_nodes: list[dict[str, Any]] = []
    seen_upstream: set[tuple[str, str]] = {target_key}
    seen_downstream: set[tuple[str, str]] = {target_key}
    partial_errors: list[dict[str, str]] = []
    truncated = False

    def _within_cap() -> bool:
        return len(summaries) < MAX_CHAIN_DOCS

    async def _fetch_downstream(src_dt: str, src_name: str) -> list[tuple[str, str, dict[str, Any]]]:
        # 下游用 Frappe 表单“关联”栏的官方方法一次取齐：凡有链接栏指到这张单的单据都带回，自定义单据不用另外登记。
        # 原来是 8 种标准单据的手写关系表，漏掉自定义单据（#4268 第 4 条）。权限由官方方法按调用人逐类核。
        nonlocal truncated
        from backend.modules.platform.agent_runtime.public import LINKED_DOCS_METHOD

        res = await read_fn(
            "erp_call_method",
            {"method": LINKED_DOCS_METHOD, "args": {"doctype": src_dt, "docname": src_name}},
        )
        if not isinstance(res, Mapping) or res.get("status") == "error":
            partial_errors.append({
                "step": f"downstream:{src_dt}",
                "message": str((res or {}).get("message") or "查询失败")[:160],
            })
            return []
        sources.update(str(s) for s in (res.get("sources") or []) if s)
        linked = res.get("payload") if isinstance(res.get("payload"), Mapping) else {}
        found: list[tuple[str, str, dict[str, Any]]] = []
        local_seen: set[tuple[str, str]] = set()
        for child_dt, info in linked.items():
            docs = info.get("docs") if isinstance(info, Mapping) else None
            if not isinstance(docs, list) or not _SAFE_DOCTYPE_RE.fullmatch(str(child_dt)):
                continue
            if len(docs) > 15 or info.get("truncated"):
                truncated = True
            for row in docs[:15]:
                if not isinstance(row, Mapping) or row.get("docstatus") == 2:
                    continue
                if dn := str(row.get("name") or "").strip():
                    pair = (str(child_dt), dn)
                    if pair != (src_dt, src_name) and pair not in local_seen:
                        local_seen.add(pair)
                        found.append((pair[0], dn, _extract_doc_summary(pair[0], row)))
        return found

    # 上游串查（逐单校验读权限；无权或失败单据不入链，仅记入 warnings）。
    initial_up_refs, up_trunc = _extract_upstream_refs(clean_dt, target_doc)
    if up_trunc:
        truncated = True
    up_queue: list[tuple[str, str, int]] = [(dt, dn, 1) for dt, dn in initial_up_refs]
    while up_queue:
        u_dt, u_dn, hop = up_queue.pop(0)
        pair = (u_dt, u_dn)
        if pair in seen_upstream:
            continue
        if not _within_cap():
            truncated = True
            break
        seen_upstream.add(pair)
        doc_res = await read_fn("erp_get_document", {"doctype": u_dt, "name": u_dn})
        doc_obj = doc_res.get("payload") if isinstance(doc_res, Mapping) else None
        if isinstance(doc_res, Mapping) and doc_res.get("status") != "error" and isinstance(doc_obj, Mapping):
            sources.update(str(s) for s in (doc_res.get("sources") or []) if s)
            summary = _extract_doc_summary(u_dt, doc_obj)
            summaries[pair] = summary
            upstream_nodes.append({"doctype": u_dt, "name": u_dn, "hop": hop, "summary": summary})
            if hop < depth:
                next_refs, child_trunc = _extract_upstream_refs(u_dt, doc_obj)
                if child_trunc:
                    truncated = True
                unseen_next = [ref for ref in next_refs if ref not in seen_upstream]
                if unseen_next:
                    if len(upstream_nodes) <= 6:
                        for next_dt, next_dn in unseen_next:
                            up_queue.append((next_dt, next_dn, hop + 1))
                    else:
                        truncated = True
        else:
            partial_errors.append({
                "step": f"upstream:{u_dt}",
                "message": str((doc_res or {}).get("message") or "上游单据读取失败或无权限")[:160],
            })

    # 下游串查（全部走带权限过滤的 frappe.client.get_list，严控深度与扩展上限）。
    down_queue: list[tuple[str, str, int]] = [(clean_dt, clean_name, 0)]
    expanded_down: set[tuple[str, str]] = set()
    while down_queue:
        if not _within_cap():
            truncated = True
            break
        src_dt, src_name, hop = down_queue.pop(0)
        if hop >= depth or (src_dt, src_name) in expanded_down:
            continue
        if len(expanded_down) >= 5:
            truncated = True
            break
        expanded_down.add((src_dt, src_name))
        for d_dt, d_dn, row_summary in await _fetch_downstream(src_dt, src_name):
            pair = (d_dt, d_dn)
            if pair in seen_downstream or pair in seen_upstream:
                continue
            if not _within_cap():
                truncated = True
                break
            seen_downstream.add(pair)
            summaries[pair] = row_summary
            downstream_nodes.append({"doctype": d_dt, "name": d_dn, "hop": hop + 1, "summary": row_summary})
            if hop + 1 < depth and d_dt != "Payment Entry":
                if len(expanded_down) + len(down_queue) < 5:
                    down_queue.append((d_dt, d_dn, hop + 1))
                else:
                    truncated = True

    # 按单据类型批量做一次中文栏名与人话状态翻译（严格复用总监只读身份，失败不阻断）。
    from backend.modules.platform.operations.public import apply_table_display, table_display

    display_fn = ctx.table_display_fn or table_display
    grouped_rows: dict[str, list[tuple[tuple[str, str], dict[str, Any]]]] = {}
    for pair, row in summaries.items():
        grouped_rows.setdefault(pair[0], []).append((pair, row))
    human_by_pair: dict[tuple[str, str], tuple[str, dict[str, Any]]] = {}
    for dt, items in grouped_rows.items():
        rows_list = [row for _, row in items]
        cols = _ordered_row_columns({}, rows_list)
        try:
            from backend.kernel.runtime.public import acting_agent

            with acting_agent("director_agent"):
                disp = await display_fn({"erp": {"doctype": dt}, "columns": cols, "rows": rows_list})
        except Exception:  # noqa: BLE001
            disp = None
        if isinstance(disp, Mapping) and disp:
            translated = apply_table_display(rows_list, disp, columns=cols)
            dt_label = str(translated.get("source") or dt)
            for (pair, _raw), t_row in zip(items, translated.get("rows") or []):
                human_by_pair[pair] = (dt_label, t_row)

    def _decorate(pair: tuple[str, str], base: dict[str, Any]) -> dict[str, Any]:
        dt_label, t_row = human_by_pair.get(pair, (pair[0], base["summary"]))
        return {**base, "doctype_label": dt_label, "display": t_row}

    traced_pairs = set(summaries.keys())
    names_by_doctype: dict[str, list[str]] = {}
    for dt, dn in sorted(traced_pairs):
        names_by_doctype.setdefault(dt, []).append(dn)

    # 按单据类型精确配对查询整条链的真实原件附件（避免跨类型同号记录挤占分页上限）。
    attachments: list[dict[str, Any]] = []
    seen_file_ids: set[str] = set()
    for dt, dt_names in names_by_doctype.items():
        remaining_files = MAX_CHAIN_ATTACHMENTS - len(attachments)
        if remaining_files <= 0:
            truncated = True
            break
        file_res = await _parent_scoped_reader_for_turn(ctx, "File")(
            "erp_call_method",
            {
                "method": "frappe.client.get_list",
                "args": {
                    "doctype": "File",
                    "fields": ["name", "file_name", "file_url", "file_size", "attached_to_doctype", "attached_to_name", "is_private", "creation"],
                    "filters": [
                        ["attached_to_doctype", "=", dt],
                        ["attached_to_name", "in", dt_names],
                        ["is_folder", "=", 0],
                        ["file_name", "not like", "legacy-%.json"],
                    ],
                    "order_by": "creation desc",
                    "limit_page_length": remaining_files,
                },
            },
        )
        if not isinstance(file_res, Mapping) or file_res.get("status") == "error":
            partial_errors.append({
                "step": f"attachments:{dt}",
                "message": str((file_res or {}).get("message") or "附件查询失败")[:160],
            })
            continue
        file_rows = file_res.get("rows") or []
        if len(file_rows) >= remaining_files:
            truncated = True
        for frow in file_rows:
            if not isinstance(frow, Mapping):
                continue
            att_pair = (str(frow.get("attached_to_doctype") or "").strip(), str(frow.get("attached_to_name") or "").strip())
            fid = str(frow.get("name") or "")
            if att_pair not in traced_pairs or _is_internal_noise_file(frow) or (fid and fid in seen_file_ids):
                continue
            if fid:
                seen_file_ids.add(fid)
            attachments.append({
                "file_id": fid,
                "file_name": str(frow.get("file_name") or ""),
                "file_url": str(frow.get("file_url") or ""),
                "file_size": int(frow.get("file_size") or 0),
                "attached_to_doctype": att_pair[0],
                "attached_to_doctype_label": human_by_pair.get(att_pair, (att_pair[0], {}))[0],
                "attached_to_name": att_pair[1],
                "is_private": bool(frow.get("is_private")),
            })

    # 按单据类型精确配对查询整条链的关键时间线评论。
    timeline: list[dict[str, Any]] = []
    seen_comment_ids: set[str] = set()
    for dt, dt_names in names_by_doctype.items():
        remaining_comments = MAX_CHAIN_TIMELINE - len(timeline)
        if remaining_comments <= 0:
            truncated = True
            break
        comment_res = await _parent_scoped_reader_for_turn(ctx, "Comment")(
            "erp_call_method",
            {
                "method": "frappe.client.get_list",
                "args": {
                    "doctype": "Comment",
                    "fields": ["name", "comment_type", "reference_doctype", "reference_name", "content", "creation", "owner"],
                    "filters": [
                        ["reference_doctype", "=", dt],
                        ["reference_name", "in", dt_names],
                        ["comment_type", "in", ["Comment", "Info"]],
                    ],
                    "order_by": "creation desc",
                    "limit_page_length": remaining_comments,
                },
            },
        )
        if not isinstance(comment_res, Mapping) or comment_res.get("status") == "error":
            partial_errors.append({
                "step": f"timeline:{dt}",
                "message": str((comment_res or {}).get("message") or "评论查询失败")[:160],
            })
            continue
        comment_rows = comment_res.get("rows") or []
        if len(comment_rows) >= remaining_comments:
            truncated = True
        for crow in comment_rows:
            if not isinstance(crow, Mapping):
                continue
            ref_pair = (str(crow.get("reference_doctype") or "").strip(), str(crow.get("reference_name") or "").strip())
            cid = str(crow.get("name") or "")
            if ref_pair not in traced_pairs or (cid and cid in seen_comment_ids):
                continue
            plain = re.sub(r"\s+", " ", _HTML_TAG_RE.sub(" ", str(crow.get("content") or ""))).strip()
            if not plain:
                continue
            if cid:
                seen_comment_ids.add(cid)
            timeline.append({
                "reference_doctype": ref_pair[0],
                "reference_doctype_label": human_by_pair.get(ref_pair, (ref_pair[0], {}))[0],
                "reference_name": ref_pair[1],
                "creation": str(crow.get("creation") or ""),
                "owner": str(crow.get("owner") or ""),
                "content": plain[:240],
            })
    timeline.sort(key=lambda item: item.get("creation") or "", reverse=True)

    target_decorated = _decorate(target_key, {"doctype": clean_dt, "name": clean_name, "summary": summaries[target_key]})
    final_status = "partial" if partial_errors else "ok"
    payload: dict[str, Any] = {
        "status": final_status,
        "tool": TRACE_DOCUMENT_CHAIN_TOOL,
        "target": target_decorated,
        "upstream": [_decorate((n["doctype"], n["name"]), n) for n in upstream_nodes],
        "downstream": [_decorate((n["doctype"], n["name"]), n) for n in downstream_nodes],
        "attachments": attachments,
        "timeline": timeline,
        "warnings": partial_errors,
        "summary": {
            "total_documents": len(summaries),
            "upstream_count": len(upstream_nodes),
            "downstream_count": len(downstream_nodes),
            "attachment_count": len(attachments),
            "timeline_count": len(timeline),
            "warning_count": len(partial_errors),
            "truncated": truncated,
        },
        "sources": sorted(sources),
    }
    result_index = len(ctx.erp_results) + 1
    payload["result_index"] = result_index
    ctx.erp_results.append(payload)
    _append_ui_action(ctx, {
        "kind": "open_doc",
        "doctype": clean_dt,
        "name": clean_name,
        "label": f"{target_decorated['doctype_label']} {clean_name}",
    })
    ctx.tool_calls.append({"tool": TRACE_DOCUMENT_CHAIN_TOOL, "status": final_status, "sources": payload["sources"]})
    return json.dumps(payload, ensure_ascii=False, default=str)


def _append_ui_action(ctx: BotTurnContext, action: Mapping[str, Any]) -> None:
    """Append a deduplicated light display action for streaming via AG-UI CustomEvent."""
    clean = dict(action)
    # 结果卡没有页面、单据栏，靠 card_id 区分；不带它，同一轮第二张卡会被当成重复吞掉。
    key = (
        str(clean.get("kind") or ""),
        str(clean.get("view_id") or clean.get("doctype") or ""),
        str(clean.get("path") or clean.get("name") or ""),
        json.dumps(clean.get("query") or {}, sort_keys=True, ensure_ascii=False),
        str(clean.get("card_id") or ""),
    )
    for existing in ctx.ui_actions:
        existing_key = (
            str(existing.get("kind") or ""),
            str(existing.get("view_id") or existing.get("doctype") or ""),
            str(existing.get("path") or existing.get("name") or ""),
            json.dumps(existing.get("query") or {}, sort_keys=True, ensure_ascii=False),
            str(existing.get("card_id") or ""),
        )
        if existing_key == key:
            return
    ctx.ui_actions.append(clean)


def _projected_views_loader(
    projected_catalog: Mapping[str, Any] | None,
) -> Callable[[Mapping[str, Any]], list[dict[str, Any]]] | None:
    if not isinstance(projected_catalog, Mapping):
        return None
    from backend.modules.platform.operations.public import view_visible

    catalog_views = [dict(v) for v in (projected_catalog.get("views") or ()) if isinstance(v, Mapping)]

    def _loader(claims: Mapping[str, Any]) -> list[dict[str, Any]]:
        claims_dict = dict(claims)
        return [
            dict(view)
            for view in catalog_views
            if view_visible(claims_dict, list(view.get("permissions") or ()))
        ]

    return _loader


async def _load_turn_session_projection(
    claims: Mapping[str, Any] | None,
) -> tuple[Callable[[Mapping[str, Any]], list[dict[str, Any]]] | None, str]:
    try:
        from backend.modules.platform.operations.public import load_session_catalog_projection

        projected_catalog, glossary = await load_session_catalog_projection(claims)
        return _projected_views_loader(projected_catalog), glossary
    except Exception as exc:  # noqa: BLE001 - 目录或启动读口异常优雅降级，不拖垮总管问答
        logger.warning("supervisor session catalog projection skipped: %s", type(exc).__name__)
        return None, ""


def _visible_views_for_claims(ctx: BotTurnContext) -> list[dict[str, Any]]:
    """当前登录人看得到的页面。标了 owner_only 的来源（读消息、日报原文）只留给老板和管理员本人会话，
    别人拿到的页面条目里没有这条来源：可见页面提示和按页面取数都从这里取，所以只滤这一处。"""
    if ctx.views_loader_fn is not None:
        views = [dict(v) for v in (ctx.views_loader_fn(ctx.claims) or ()) if isinstance(v, Mapping)]
    else:
        try:
            from backend.modules.platform.operations.public import load_view_catalog, view_visible

            catalog = load_view_catalog()
        except Exception:
            return []
        claims_dict = dict(ctx.claims)
        views = [
            dict(view)
            for view in (catalog.get("views") or ())
            if isinstance(view, Mapping) and view_visible(claims_dict, list(view.get("permissions") or ()))
        ]
    if not _is_admin_own_session(ctx):
        for view in views:
            if any(isinstance(item, Mapping) and item.get("owner_only") for item in view.get("sources") or ()):
                view["sources"] = [item for item in view["sources"] if not (isinstance(item, Mapping) and item.get("owner_only"))]
    return views


def _load_column_dictionary_for_ctx(ctx: BotTurnContext) -> Mapping[str, Any] | None:
    if ctx.column_dict_loader_fn is not None:
        return ctx.column_dict_loader_fn()
    try:
        from backend.modules.platform.operations.public import load_column_dictionary

        return load_column_dictionary()
    except Exception:
        return None


def _format_visible_views_prompt(views: Sequence[Mapping[str, Any]]) -> str:
    if not views:
        return ""
    lines = ["## 当前登录人可见业务页面目录（仅允许使用下列 view_id 与括号内真实生效参数调用 open_erp_view；标了“来源”的页面可用 read_view_data 取到和页面同一份数）"]
    for view in views:
        vid = str(view.get("view_id") or "").strip()
        title = str(view.get("title") or vid).strip()
        if not vid:
            continue
        applied = [p for p in (view.get("params") or ()) if isinstance(p, Mapping) and p.get("applied_by_page")]
        param_parts: list[str] = []
        for p in applied:
            name = str(p.get("name") or "")
            if not name or name == "t":
                continue
            vals = p.get("values") or []
            param_parts.append(f"{name}={'|'.join(str(v) for v in vals)}" if vals else name)
        datasets = [str(ds) for ds in (view.get("datasets") or ()) if ds]
        suffix = []
        if param_parts:
            suffix.append(f"参数: {', '.join(param_parts)}")
        if datasets:
            suffix.append(f"表筛数据集: {', '.join(datasets)}")
        # 页面目录登记的别名一并给：用户常按别名问（如“镀膜外发”对“晶片加工”页），只给标题时总管对不上页面，
        # 就自己拿原始单据重算，和页面口径不一样（#4414，D09 委外镀膜未回答成 11 单，页面是 6 单）。
        aliases = [str(a).strip() for a in (view.get("aliases") or ()) if str(a or "").strip() and str(a).strip() != title]
        if aliases:
            suffix.append(f"又叫: {'、'.join(aliases)}")
        source_ids = [str(item.get("id")) for item in (view.get("sources") or ()) if isinstance(item, Mapping) and item.get("id")]
        if source_ids:
            suffix.append(f"来源: {', '.join(source_ids)}")
        detail = f"（{'；'.join(suffix)}）" if suffix else ""
        lines.append(f"- `{vid}` {title}{detail}")
    return "\n".join(lines) if len(lines) > 1 else ""


def _resolve_table_transform(
    view: Mapping[str, Any], raw: Any, dictionary: Mapping[str, Any] | None,
) -> tuple[str | None, str | None]:
    """Validate table filter/sort/columns against column_dictionary and base64url-encode."""
    datasets = [str(item) for item in (view.get("datasets") or ()) if item]
    if not datasets:
        return None, f"页面 {view.get('view_id')} 不支持表内筛选排序参数 table"
    if not isinstance(dictionary, Mapping):
        return None, "列字典不可用，无法应用 table 参数"
    if not isinstance(raw, Mapping) or set(raw) - {"dataset_id", "filter", "sort", "columns"}:
        return None, "table 仅支持 dataset_id、filter、sort、columns 字段"
    dataset_id = str(raw.get("dataset_id") or (datasets[0] if len(datasets) == 1 else "")).strip()
    dataset = (dictionary.get("datasets") or {}).get(dataset_id)
    if dataset_id not in datasets or not isinstance(dataset, Mapping):
        return None, f"table.dataset_id 必须属于 {datasets}"
    fields = list(dataset.get("fields") or ())
    table: dict[str, Any] = {"dataset_id": dataset_id}
    if (filters := raw.get("filter")) is not None:
        if not isinstance(filters, list) or not filters or len(filters) > 6:
            return None, "table.filter 必须为 1~6 条条件列表"
        norm_filters = []
        for item in filters:
            if not isinstance(item, Mapping) or set(item) - {"field", "op", "value"}:
                return None, "table.filter 每项仅支持 field/op/value"
            fname, op, val = str(item.get("field") or ""), str(item.get("op") or ""), item.get("value")
            if fname not in fields or op not in _TABLE_FILTER_OPS:
                return None, f"table.filter 字段或运算符非法（允许字段：{fields}）"
            if isinstance(val, bool) or not isinstance(val, (str, int, float)) or len(str(val)) > 100:
                return None, "table.filter.value 必须为短字符串或数字"
            norm_filters.append({"field": fname, "op": op, "value": val})
        table["filter"] = norm_filters
    if (sort := raw.get("sort")) is not None:
        if not isinstance(sort, Mapping) or set(sort) - {"field", "dir"}:
            return None, "table.sort 仅支持 field/dir"
        sfield, sdir = str(sort.get("field") or ""), str(sort.get("dir") or "")
        if sfield not in fields or sdir not in _TABLE_SORT_DIRS:
            return None, f"table.sort 字段或方向非法（允许字段：{fields}）"
        table["sort"] = {"field": sfield, "dir": sdir}
    if (cols := raw.get("columns")) is not None:
        if not isinstance(cols, list) or not cols or any(not isinstance(c, str) or c not in fields for c in cols):
            return None, f"table.columns 必须为允许字段列表：{fields}"
        table["columns"] = list(dict.fromkeys(cols))
    if len(table) == 1:
        return None, "table 至少需要提供 filter、sort 或 columns 之一"
    raw_bytes = json.dumps(table, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    return base64.urlsafe_b64encode(raw_bytes).rstrip(b"=").decode("ascii"), None


def _resolve_open_view(
    views: Sequence[Mapping[str, Any]],
    *,
    view_id: str,
    params: Mapping[str, Any] | None = None,
    table: Mapping[str, Any] | None = None,
    label: str = "",
    column_dictionary: Mapping[str, Any] | None = None,
) -> tuple[dict[str, Any] | None, str | None]:
    """Validate view_id visibility, applied_by_page params, and optional table transform."""
    clean_vid = str(view_id or "").strip()
    view = next((v for v in views if str(v.get("view_id") or "") == clean_vid), None)
    if view is None:
        return None, f"未找到页面 {clean_vid!r} 或当前登录账号无权限查看"

    specs = {
        str(p.get("name") or ""): p
        for p in (view.get("params") or ())
        if isinstance(p, Mapping) and p.get("name")
    }
    applied_names = sorted(name for name, spec in specs.items() if spec.get("applied_by_page") and name != "t")
    path_params: dict[str, str] = {}
    query_params: dict[str, str] = {}
    for key, raw in (params or {}).items():
        if raw is None or str(raw).strip() == "":
            continue
        k = str(key).strip()
        spec = specs.get(k)
        if spec is None or not spec.get("applied_by_page") or k == "t":
            hint = f"允许参数：{applied_names}" if applied_names else "该页面不接受额外筛选参数"
            return None, f"页面 {clean_vid} 不支持参数 {k!r}（{hint}）"
        val = str(raw).strip()
        if len(val) > 160 or any(ord(c) < 32 for c in val):
            return None, f"参数 {k!r} 格式不合法"
        ptype = str(spec.get("type") or "string")
        if ptype == "enum":
            allowed = [str(v) for v in (spec.get("values") or ())]
            aliases = {str(ak): str(av) for ak, av in (spec.get("aliases") or {}).items()}
            if val not in allowed and val in aliases:
                val = aliases[val]
            if val not in allowed:
                return None, f"参数 {k!r} 取值非法，仅允许：{allowed}"
        elif ptype == "int":
            if not _SAFE_INT_RE.fullmatch(val):
                return None, f"参数 {k!r} 必须为整数"
        elif ptype == "month":
            if match := _SAFE_YEAR_MONTH_RE.fullmatch(val):
                val = f"{match.group(1)}-{int(match.group(2)):02d}"
            elif match := _SAFE_SHORT_MONTH_RE.fullmatch(val):
                val = f"{int(match.group(1)):02d}"
            else:
                return None, f"参数 {k!r} 必须为 YYYY-MM 或 1~12 月份"
        elif ptype == "date":
            if not _SAFE_DATE_RE.fullmatch(val):
                return None, f"参数 {k!r} 必须为 YYYY-MM-DD 日期"
        if spec.get("in") == "path":
            path_params[k] = val
        else:
            query_params[k] = val

    for name, spec in specs.items():
        if spec.get("required") and name not in path_params and name not in query_params:
            return None, f"页面 {clean_vid} 缺少必填参数 {name!r}"

    route = view.get("route") if isinstance(view.get("route"), Mapping) else {}
    merged_path_params = {**{str(k): str(v) for k, v in (route.get("params") or {}).items()}, **path_params}
    raw_path = str(view.get("route_path") or "").strip()
    for pkey, pval in merged_path_params.items():
        raw_path = raw_path.replace(f":{pkey}", quote(pval, safe=""))
    if not raw_path.startswith("/") or ".." in raw_path or "://" in raw_path or "/:" in raw_path:
        return None, f"页面 {clean_vid} 路径解析失败"

    merged_query = {**{str(k): str(v) for k, v in (route.get("query") or {}).items()}, **query_params}
    if table:
        encoded_t, err = _resolve_table_transform(view, table, column_dictionary)
        if err:
            return None, err
        if encoded_t:
            merged_query["t"] = encoded_t

    clean_label = str(label or "").strip()[:60] or str(view.get("title") or clean_vid)
    return {
        "kind": "navigate",
        "view_id": clean_vid,
        "path": raw_path,
        "query": merged_query,
        "label": clean_label,
    }, None


async def _invoke_open_erp_view(
    ctx: BotTurnContext,
    *,
    view_id: str,
    params_json: str = "{}",
    table_json: str = "",
    label: str = "",
) -> str:
    """只读轻展示动作：校验权限与页面真实生效参数后，发出官方 AG-UI 跳页事件。"""
    try:
        params = _parse_json_arg(params_json, expected_type=dict, field_name="params_json") if str(params_json or "").strip() else {}
        table = _parse_json_arg(table_json, expected_type=dict, field_name="table_json") if str(table_json or "").strip() else None
    except (ValueError, json.JSONDecodeError) as exc:
        ctx.tool_calls.append({"tool": OPEN_ERP_VIEW_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": OPEN_ERP_VIEW_TOOL, "message": str(exc)}, ensure_ascii=False)

    views = _visible_views_for_claims(ctx)
    col_dict = _load_column_dictionary_for_ctx(ctx) if table else None
    action, err = _resolve_open_view(
        views, view_id=view_id, params=params, table=table, label=label, column_dictionary=col_dict,
    )
    if err or action is None:
        ctx.tool_calls.append({"tool": OPEN_ERP_VIEW_TOOL, "status": "rejected", "sources": []})
        return json.dumps({"status": "rejected", "tool": OPEN_ERP_VIEW_TOOL, "message": err or "无法打开该页面"}, ensure_ascii=False)

    _append_ui_action(ctx, action)
    ctx.tool_calls.append({"tool": OPEN_ERP_VIEW_TOOL, "status": "ok", "sources": [f"view:{action['view_id']}"]})
    return json.dumps({
        "status": "ok",
        "tool": OPEN_ERP_VIEW_TOOL,
        "action": action,
        "message": f"已向界面发出打开「{action['label']}」页面的展示指令。",
    }, ensure_ascii=False)


async def _invoke_read_view_data(ctx: BotTurnContext, *, view_id: str, source_id: str = "", params_json: str = "{}") -> str:
    """按页面登记的来源取数（所有者 12-12 页面取数合同，#4271）：页面的数总管照同一份登记取到。

    不带 source_id 只列这页登记了哪些来源和能接的条件；带上就照登记跑，不接自由筛选。
    必须是已验证公司的本人身份：``run_erp_read`` 在身份缺失时会退回角色账号，那样和页面上本人看到的数不是一回事。
    """

    def reply(status: str, **extra: Any) -> str:
        ctx.tool_calls.append({"tool": READ_VIEW_DATA_TOOL, "status": status, "sources": [f"view:{view_id}"] if status == "ok" else []})
        return json.dumps({"status": status, "tool": READ_VIEW_DATA_TOOL, **extra}, ensure_ascii=False, default=str)

    view_id = str(view_id or "").strip()
    source_id = str(source_id or "").strip()
    view = next((item for item in _visible_views_for_claims(ctx) if item.get("view_id") == view_id), None)
    if view is None:
        return reply("rejected", message="没有这个页面，或当前登录人看不到它；view_id 只能取可见业务页面目录里的。")
    sources = [item for item in view.get("sources") or () if isinstance(item, Mapping)]
    if not sources:
        return reply("no_sources", view_id=view_id, message=f"「{view.get('title')}」还没登记取数来源，请改用报表或单据工具查。")
    if not source_id:
        return reply("ok", view_id=view_id, title=view.get("title"), sources=[
            {key: item.get(key) for key in ("id", "title", "report_name", "doctype", "params") if item.get(key)} for item in sources
        ])
    company = str(ctx.claims.get("verified_company") or "").strip()
    if not company:
        return reply("rejected", message="当前会话没有已验证的公司身份，不能按页面取数。")
    try:
        params = _parse_json_arg(params_json, expected_type=dict, field_name="params_json") if str(params_json or "").strip() else {}
        from backend.modules.platform.operations.public import resolve_view_source

        call = resolve_view_source(view, source_id, params, company=company)
    except (ValueError, json.JSONDecodeError) as exc:
        return reply("error", view_id=view_id, source_id=source_id, message=str(exc))
    if call["kind"] == "list":
        # 单据列表来源：和页面 useList 同一个账本接口、同一份栏位和筛选，走总管现有的读单据列表（本人身份、禁查名单照旧）。
        # 明细一次最多带回读链的上限行数，超了会标还有下一页；页面上的合计是单独登记的聚合来源，不靠这里的行数。
        args = dict(call["args"])
        if args.get("group_by") or args.get("or_filters"):
            # 按栏分组或“任一条件成立”的列表：读单据列表那条路不收这两样，改走同一个官方取数方法 frappe.client.get_list（同写法）。
            args["limit_page_length"] = args.pop("limit")
            raw = await _invoke_erp_read(ctx, "erp_call_method", {"method": "frappe.client.get_list", "args": args})
        else:
            raw = await _invoke_erp_read(ctx, "erp_list_documents", args)
    else:
        report_name = call["args"]["report_name"]
        async with ctx.report_locks.setdefault(report_name, asyncio.Lock()):
            raw = await _invoke_report_run(ctx, report_name, call["args"], check_filters=False)
    try:
        out = json.loads(raw)
    except ValueError:
        return raw
    if isinstance(out, dict):
        # 取到的数出自哪页哪条来源、实际用了什么条件，一起带回，回答时照这个说口径。
        out.update({"view_id": view_id, "source_id": source_id, "applied_filters": call["args"]["filters"]})
        index = out.get("result_index")
        if isinstance(index, int) and 0 < index <= len(ctx.erp_results):
            # 结果卡底部“打开对应页”和口径行用。
            ctx.erp_results[index - 1]["view_ref"] = {"view_id": view_id, "source_id": source_id,
                                                      "filters": call["args"]["filters"]}
    return json.dumps(out, ensure_ascii=False, default=str)


# 一次点名同一页面的几个来源（终稿 2.3）。为什么：问“这页上的几个数”原先一个来源一轮模型往返，
# 一问常要三四轮；现在一次点名、服务端并排取。不做“整页全取”：很多来源带必填条件，只能由模型点名。
# 上限 6 个、同时最多 3 个（不给账本加压）；同表仍排队、每轮报表额度照旧（都在 _invoke_read_view_data 里）。
MAX_VIEW_SOURCES_PER_CALL = 6
VIEW_SOURCES_CONCURRENCY = 3
# 几个来源合在一次回包里的总上限（单来源仍是 24KB）；完整行照旧存在各自的 result_index。
VIEW_SOURCES_CONTEXT_BYTES = 48 * 1024


async def _invoke_read_view_sources(ctx: BotTurnContext, *, view_id: str, sources_json: str) -> str:
    def error(message: str) -> str:
        return json.dumps({"status": "error", "tool": READ_VIEW_DATA_TOOL, "view_id": view_id, "message": message},
                          ensure_ascii=False)

    try:
        items = _parse_json_arg(sources_json, expected_type=list, field_name="sources_json")
    except (ValueError, json.JSONDecodeError) as exc:
        return error(str(exc))
    picks: list[tuple[str, dict[str, Any]]] = []
    for item in items:
        source_id = str(item.get("source_id") or "").strip() if isinstance(item, Mapping) else ""
        params = item.get("params") if isinstance(item, Mapping) else None
        if not source_id or not isinstance(params if params is not None else {}, Mapping):
            return error('sources_json 每项写成 {"source_id": "来源id", "params": {该来源列出的条件}}。')
        picks.append((source_id, dict(params or {})))
    if not picks or len(picks) > MAX_VIEW_SOURCES_PER_CALL:
        return error(f"sources_json 一次点名 1～{MAX_VIEW_SOURCES_PER_CALL} 个来源。")

    gate = asyncio.Semaphore(VIEW_SOURCES_CONCURRENCY)

    async def one(source_id: str, params: dict[str, Any]) -> dict[str, Any]:
        try:
            async with gate:
                raw = await _invoke_read_view_data(ctx, view_id=view_id, source_id=source_id,
                                                   params_json=json.dumps(params, ensure_ascii=False))
            out = json.loads(raw)
        except Exception as exc:  # noqa: BLE001  一个来源出错不拖累其他来源，各自报状态
            logger.warning("read_view_data source failed: %s", type(exc).__name__)
            out = {"status": "error", "message": "这个来源没取到数"}
        if not isinstance(out, dict):
            out = {"status": "ok", "payload": out}
        out.setdefault("status", "ok")
        out["source_id"] = source_id
        return out

    results = await asyncio.gather(*(one(source_id, params) for source_id, params in picks))
    budget = max(8 * 1024, VIEW_SOURCES_CONTEXT_BYTES // len(results))
    parts = [json.loads(_bounded_tool_json_for_context(out, max_bytes=budget)) for out in results]
    failed = [part["source_id"] for part in parts if part.get("status") != "ok"]
    return json.dumps({
        "status": "ok" if len(failed) < len(parts) else "error",
        "tool": READ_VIEW_DATA_TOOL,
        "view_id": view_id,
        "results": parts,
        "message": ("各来源分开给状态和 result_index。" + (
            f"{'、'.join(failed)} 没取到数，答复里照实说没取到，不能当 0 报。" if failed else "")),
    }, ensure_ascii=False, default=str)


# ---- 只读结果卡（总管提速第一期批 C，终稿 2.4）----
# 为什么：长表格写进正文，手机上要左右滑，模型逐字抄表也慢（第零期末轮成文占 46%）。改成模型按本轮查账结果编号
# 点名，服务端照结果原样出卡；卡上每个数都出自本轮某个已返回的结果，模型不写数字。
RESULT_CARDS_CAP = "result_cards.v1"
MAX_RESULT_CARDS = 3
MAX_CARD_COLUMNS = 5
MAX_CARD_ROWS = 8
_CARD_NUMBER_RE = re.compile(r"\d[\d,]*\.\d+|\d[\d,]*(?=\s*(?:万元|万|元))")


def _card_number_text(value: Any, fmt: str = "") -> str:
    """精确小数格式化（千分位）；金额两位小数。不经浮点换算。"""
    from decimal import Decimal, InvalidOperation

    if value is None or isinstance(value, bool):
        return ""
    if isinstance(value, (int, float, Decimal)) or (isinstance(value, str) and re.fullmatch(r"-?\d+(\.\d+)?", value.strip())):
        try:
            number = Decimal(str(value).strip())
        except InvalidOperation:
            return str(value)
        if fmt == "decimal2":
            return f"{number.quantize(Decimal('0.01')):,}"
        if number == number.to_integral_value():
            return f"{int(number):,}"
        return f"{number.normalize():,f}"
    return str(value)


def _card_wan_text(value: Any) -> str:
    """一万以上的金额补“约 N 万”的写法，由服务端算好，模型照抄不换算。"""
    from decimal import Decimal, InvalidOperation

    try:
        number = Decimal(str(value))
    except (InvalidOperation, ValueError):
        return ""
    if abs(number) < 10000:
        return ""
    return f"约 {(number / Decimal(10000)).quantize(Decimal('0.01')):,} 万"


def _card_column_role(fmt: str, values: Sequence[Any], text_seen: int) -> tuple[str, bool]:
    if fmt == "decimal2":
        return "amount", True
    if fmt == "int" or (values and all(isinstance(v, (int, float)) and not isinstance(v, bool) for v in values if v is not None)
                        and any(v is not None for v in values)):
        return "qty", False
    return ("title" if text_seen == 0 else "sub" if text_seen == 1 else "text"), False


_INTERNAL_CARD_CODE_RE = re.compile(
    r"(?i)\b(?:BOS|BH|ACC|SAL|PUR|MAT|STO|SINV|PINV|PAY|CUST|SUP|SUPP|EMP)-[A-Za-z0-9-]+|\b[A-Z]{2,8}-\d[A-Za-z0-9-]*|[0-9a-f]{12,}"
)
_CARD_SCALAR_LABELS = (
    ("customer", "客户", False), ("supplier", "供应商", False), ("party", "往来方", False), ("warehouse", "仓库", True),
    ("furnace_no", "炉号", False), ("spec", "规格", False), ("annual_round_label", "轮次", False),
    ("workshop_label", "车间", True), ("floor_label", "楼层", True), ("person", "员工", False), ("item_group", "分类", True),
)


def _human_card_filters(filters: Mapping[str, Any], source_label: str = "") -> list[str]:
    """结果卡底部只留简洁可读的标量中文条件；全为复杂列表、内部编号或无条件时只显中文来源名。"""
    def as_date(val: Any) -> str:
        return val.strip() if isinstance(val, str) and _SAFE_DATE_RE.fullmatch(val.strip()) else ""

    d1, d2 = as_date(filters.get("from_date") or filters.get("from")), as_date(filters.get("to_date") or filters.get("to"))
    if not (d1 or d2):
        for k in ("posting_date", "transaction_date", "bill_date"):
            if (isinstance(dv := filters.get(k), (list, tuple)) and len(dv) == 2
                    and str(dv[0]).lower() == "between" and isinstance(dv[1], (list, tuple)) and len(dv[1]) == 2):
                d1, d2 = as_date(dv[1][0]), as_date(dv[1][1])
                break
    sr = as_date(filters.get("report_date"))
    period = ((d1 if d1 == d2 else f"{d1} 至 {d2}") if (d1 and d2) else f"{d1} 起" if d1 else f"截至 {d2 or sr}" if (d2 or sr) else "")
    if not period:
        period = (
            next((d for k in ("date", "day", "business_date", "posting_date", "transaction_date") if (d := as_date(filters.get(k)))), "")
            or next((v.strip() for k in ("month", "month_detail") if isinstance(v := filters.get(k), str) and _SAFE_YEAR_MONTH_RE.fullmatch(v.strip())), "")
            or next((f"{str(v).strip()} 年" for k in ("year", "lift_output")
                     if not isinstance(v := filters.get(k), bool) and isinstance(v, (int, str)) and re.fullmatch(r"20\d{2}", str(v).strip())), "")
        )
    items = [period] if period else []
    if isinstance(direction := filters.get("direction"), str) and direction.strip() in {"销项", "进项"}:
        items.append(direction.strip())
    for key, label, need_zh in _CARD_SCALAR_LABELS:
        val = filters.get(key)
        if isinstance(val, bool) or not isinstance(val, (str, int)):
            continue
        text = re.sub(r"\s+-\s+[A-Za-z0-9]{1,10}$", "", str(val).strip()).strip() if key == "warehouse" else str(val).strip()
        if (text and len(text) <= 36 and not any(c in text for c in "[]{}$:")
                and not _INTERNAL_CARD_CODE_RE.search(text) and (not need_zh or re.search(r"[\u4e00-\u9fff]", text))):
            items.append(f"{label}：{text}")
    if items:
        return items[:4]
    clean_src = source_label.strip()
    return [clean_src[:24]] if clean_src and re.search(r"[\u4e00-\u9fff]", clean_src) and not _INTERNAL_CARD_CODE_RE.search(clean_src) else []


def _card_source(ctx: BotTurnContext, stored: Mapping[str, Any]) -> tuple[dict[str, Any], dict[str, Any] | None]:
    ref = stored.get("view_ref") if isinstance(stored.get("view_ref"), Mapping) else {}
    params = stored.get("params") if isinstance(stored.get("params"), Mapping) else {}
    raw = ref.get("filters") if "filters" in ref else (params.get("args") if isinstance(params.get("args"), Mapping) else params).get("filters")
    filters: Mapping[str, Any] = raw if isinstance(raw, Mapping) else {
        str(it[-3]): (["between", it[-1]] if str(it[-2]).lower() == "between" else it[-1])
        for it in (raw if isinstance(raw, (list, tuple)) else ())
        if isinstance(it, (list, tuple)) and len(it) in (3, 4) and str(it[-2]).lower() in {"=", "between"}
    }
    views = _visible_views_for_claims(ctx) if ref.get("view_id") else []
    view = next((v for v in views if str(v.get("view_id") or "") == str(ref.get("view_id") or "")), None)
    table = stored.get("display_table") if isinstance(stored.get("display_table"), Mapping) else {}
    source: dict[str, Any] = {
        "filters_text": _human_card_filters(filters, str((view or {}).get("title") or table.get("source") or "")),
        "read_at": datetime.now(ZoneInfo(SUPERVISOR_TIMEZONE)).strftime("%Y-%m-%d %H:%M"),
    }
    open_view = None
    if ref.get("view_id"):
        source.update({"view_id": ref["view_id"], "source_id": ref.get("source_id") or ""})
        action, err = _resolve_open_view(views, view_id=str(ref["view_id"]), params={}, table=None, label="", column_dictionary=None)
        if action and not err:
            open_view = {key: action[key] for key in ("view_id", "path", "query", "label") if key in action}
    return source, open_view


# 汇总格只放一个数或一小段字。为什么：第一期实拍里模型把一串炉号塞进汇总格，大号字折成好几行、边栏里很挤；
# 一串编号该出小表格卡。只看长度，不猜内容。
METRIC_VALUE_MAX_CHARS = 24


def _metric_too_long(value: Any) -> bool:
    return isinstance(value, str) and len(value.strip()) > METRIC_VALUE_MAX_CHARS


def _build_result_card(ctx: BotTurnContext, spec: Mapping[str, Any], number: int) -> tuple[dict[str, Any] | None, str]:
    kind = str(spec.get("kind") or "").strip()
    title = str(spec.get("title") or "").strip()[:40]
    card_id = f"c-{uuid.uuid4().hex[:12]}"
    if kind == "metric" and spec.get("compute_index") is not None:
        try:
            index = int(spec["compute_index"])
        except (TypeError, ValueError):
            return None, f"第 {number} 张：compute_index 必须是整数。"
        if not 0 < index <= len(ctx.compute_results):
            if not ctx.compute_results:
                return None, (
                    f"第 {number} 张：本轮尚无绑定查账结果序号的计算结果；"
                    "请先用 readonly_compute 传入 input_result_indexes_json 计算后再用 compute_index: 1 出指标卡。"
                )
            return None, f"第 {number} 张：本轮没有编号 {index} 的计算结果（可用 1..{len(ctx.compute_results)}）。"
        value = ctx.compute_results[index - 1].get("result")
        fields = [str(item).strip() for item in spec.get("fields") or [] if str(item).strip()][:MAX_CARD_COLUMNS]
        if isinstance(value, Mapping):
            missing = [name for name in fields if name not in value]
            if not fields or missing:
                return None, f"第 {number} 张：fields 只能取这次计算结果里的键：{'、'.join(map(str, list(value)[:12]))}。"
            pairs = [(name, value[name]) for name in fields]
        elif isinstance(value, (int, float, str)) and not isinstance(value, bool) and len(fields) == 1:
            pairs = [(fields[0], value)]
        else:
            return None, f"第 {number} 张：这次计算结果不是单个数或“名称: 数”的字典，不能出指标卡。"
        bad = [name for name, item in pairs if isinstance(item, (Mapping, list)) or _metric_too_long(item)]
        if bad:
            return None, f"第 {number} 张：{'、'.join(bad)} 不是单个数（一串编号、长文字），不能出指标卡，改出表格卡。"
        items = [{"label": name, "value_text": _card_number_text(item, "decimal2" if isinstance(item, float) else ""),
                  "money": False, "state": "zero" if item in (0, 0.0, "0") else "value"} for name, item in pairs]
        card = {"kind": "result_metric", "card_id": card_id, "title": title or None, "items": items,
                "source": {"filters_text": [], "read_at": datetime.now(ZoneInfo(SUPERVISOR_TIMEZONE)).strftime("%Y-%m-%d %H:%M")}}
        return card, ""
    try:
        index = int(spec.get("result_index"))
    except (TypeError, ValueError):
        return None, f"第 {number} 张：要写 result_index（本轮查账结果编号）。"
    if not 0 < index <= len(ctx.erp_results):
        return None, f"第 {number} 张：本轮没有编号 {index} 的查账结果（可用 1..{len(ctx.erp_results)}）。"
    stored = ctx.erp_results[index - 1]
    table = stored.get("display_table") if isinstance(stored.get("display_table"), Mapping) else None
    rows = list((table or {}).get("rows") or [])
    if str(stored.get("status") or "ok") != "ok" or not table or not rows:
        return None, f"第 {number} 张：编号 {index} 的结果是空的或没有中文栏名，不出卡，正文照实说。"
    columns = [col for col in table.get("columns") or [] if isinstance(col, Mapping) and col.get("label")]
    labels = [str(col["label"]) for col in columns]
    wanted = [str(item).strip() for item in (spec.get("columns") if kind == "table" else spec.get("fields")) or []
              if str(item).strip()]
    unknown = [name for name in wanted if name not in labels]
    if kind not in {"table", "metric"}:
        return None, f"第 {number} 张：kind 只能是 table 或 metric。"
    if not wanted or len(wanted) > MAX_CARD_COLUMNS or unknown:
        return None, (f"第 {number} 张：栏名要从编号 {index} 结果的中文栏名里挑 1～{MAX_CARD_COLUMNS} 个："
                      f"{'、'.join(labels[:20])}" + (f"；不认识：{'、'.join(unknown)}" if unknown else "") + "。")
    by_label = {str(col["label"]): col for col in columns}
    truncated = _is_upstream_truncated(stored) or bool(stored.get("has_next_page"))
    source, open_view = _card_source(ctx, stored)
    if kind == "metric":
        if len(rows) != 1 or truncated:
            return None, f"第 {number} 张：指标卡只接单行汇总结果，编号 {index} 有 {len(rows)} 行；多行请出表格卡。"
        long_values = [name for name in wanted if _metric_too_long(rows[0].get(name))]
        if long_values:
            return None, (f"第 {number} 张：{'、'.join(long_values)} 是一串编号或长文字，放汇总格字太大、要折行，"
                          "改出表格卡（kind=table）。")
        items = []
        for name in wanted:
            fmt = str(by_label[name].get("format") or "")
            value = rows[0].get(name)
            items.append({"label": name, "value_text": _card_number_text(value, fmt) or "—", "money": fmt == "decimal2",
                          "state": "unknown" if value is None else "zero" if value in (0, 0.0) else "value"})
        return {"kind": "result_metric", "card_id": card_id, "title": title or None, "items": items,
                "source": source}, ""
    shown = rows[:MAX_CARD_ROWS]
    raw_rows = stored.get("rows") if isinstance(stored.get("rows"), list) else []
    text_seen = 0
    out_columns = []
    for name in wanted:
        fmt = str(by_label[name].get("format") or "")
        role, money = _card_column_role(fmt, [row.get(name) for row in shown], text_seen)
        text_seen += role in {"title", "sub", "text"}
        out_columns.append({"label": name, "role": role, "align": "right" if role in {"amount", "qty"} else "left",
                            "money": money, "format": fmt})
    out_rows = [[(_card_number_text(row.get(col["label"]), col["format"]) if row.get(col["label"]) is not None else None)
                 for col in out_columns] for row in shown]
    doctype = str(stored.get("source_doctype") or "")
    row_docs = None
    if doctype and len(raw_rows) >= len(shown):
        row_docs = [({"doctype": doctype, "name": str(raw.get("name"))} if isinstance(raw, Mapping) and raw.get("name") else None)
                    for raw in raw_rows[:len(shown)]]
        if not any(row_docs):
            row_docs = None
    total = None if truncated else len(rows)
    card = {"kind": "result_table", "card_id": card_id, "title": title or str(table.get("source") or "查询结果")[:40],
            "columns": [{key: col[key] for key in ("label", "role", "align", "money")} for col in out_columns],
            "rows": out_rows, "shown_rows": len(shown), "total_rows": total, "truncated": truncated, "source": source}
    if row_docs:
        card["row_docs"] = row_docs
    if open_view:
        card["open_view"] = open_view
    if truncated:
        # 上游没取全：只标已取几条，不出任何由部分行加出来的合计。
        card["notice"] = f"已取前 {len(rows)} 条，总数未知"
    return card, ""


def _card_headline(card: Mapping[str, Any]) -> str:
    if card.get("kind") == "result_metric":
        parts = []
        for item in card.get("items") or []:
            text = f"{item['label']} {item['value_text']}"
            raw = str(item.get("value_text") or "").replace(",", "")
            if item.get("money") and (wan := _card_wan_text(raw)):
                text += f"（{wan}）"
            parts.append(text)
        return "；".join(parts)
    total = card.get("total_rows")
    if total is None:
        return f"已取前 {card.get('shown_rows')} 条，总数未知"
    return f"共 {total} 条" + (f"，卡上列前 {card['shown_rows']} 条" if total > card.get("shown_rows", 0) else "")


def _card_numbers(cards: Sequence[Mapping[str, Any]]) -> set[str]:
    found: set[str] = set()
    for card in cards:
        for text in [card.get("headline_text") or ""] + [
                str(cell) for row in card.get("rows") or [] for cell in row if cell is not None] + [
                str(item.get("value_text") or "") for item in card.get("items") or []]:
            found.update(match.replace(",", "") for match in re.findall(r"\d[\d,]*(?:\.\d+)?", text))
    return found


def _text_card_mismatch(text: str, cards: Sequence[Mapping[str, Any]]) -> list[str]:
    """正文里带“元／万元”或带小数的金额片段，在卡片上找不到的（确定性比对，不替模型认定哪个对）。"""
    on_cards = _card_numbers(cards)
    return sorted({match.replace(",", "") for match in _CARD_NUMBER_RE.findall(text or "")} - on_cards)


# 一句话结论里不许有内部格式碎片（JSON、代码块）。为什么：结论原样进正文、也进对话记录。
_ANSWER_FRAGMENT_RE = re.compile(r'[{}]|```|"\w+"\s*:|\bresult_index\b|\bcard_id\b')
MAX_ANSWER_CHARS = 600


async def _invoke_show_result_cards(ctx: BotTurnContext, *, cards_json: str, answer: str = "") -> str:
    def reply(status: str, **extra: Any) -> str:
        ctx.tool_calls.append({"tool": SHOW_RESULT_CARDS_TOOL, "status": status, "sources": []})
        return json.dumps({"status": status, "tool": SHOW_RESULT_CARDS_TOOL, **extra}, ensure_ascii=False, default=str)

    try:
        specs = _parse_json_arg(cards_json, expected_type=list, field_name="cards_json")
    except (ValueError, json.JSONDecodeError) as exc:
        return reply("error", message=str(exc))
    if not specs or len(specs) > MAX_RESULT_CARDS or not all(isinstance(item, Mapping) for item in specs):
        return reply("error", message=f"cards_json 是 1～{MAX_RESULT_CARDS} 张卡的列表。")
    cards, errors = [], []
    for number, spec in enumerate(specs, start=1):
        card, error = _build_result_card(ctx, spec, number)
        if card is None:
            errors.append(error)
        else:
            card["headline_text"] = _card_headline(card)
            cards.append(card)
    if errors:
        # 有一张不合格就整批不收，告诉模型可选栏名，免得出半套卡。
        return reply("rejected", message="；".join(errors))
    headlines = [{"card_id": card["card_id"], "headline_text": card["headline_text"],
                  "shown_rows": card.get("shown_rows"), "total_rows": card.get("total_rows")} for card in cards]
    clean_answer = str(answer or "").strip()
    if clean_answer:
        # 第二期：结论和卡片同一轮出（省掉出卡后再跑一轮模型写结论，第一期实测这一轮 P50 约 4 秒）。
        # 结论里的金额必须在卡上找得到；第一次对不上退回让模型照卡改，第二次照发并在卡上标“以卡片为准”。
        if len(clean_answer) > MAX_ANSWER_CHARS or _ANSWER_FRAGMENT_RE.search(clean_answer):
            return reply("rejected", cards=headlines,
                         message=f"answer 只写给老板看的大白话结论（{MAX_ANSWER_CHARS} 字内），不带 JSON、代码或编号字段；卡片已核过，改好 answer 再调一次。")
        mismatch = _text_card_mismatch(clean_answer, cards)
        if mismatch and not ctx.answer_retried:
            ctx.answer_retried = True
            return reply("rejected", cards=headlines,
                         message=(f"answer 里的 {'、'.join(mismatch[:6])} 在卡上找不到。金额只照抄查账结果原值或下面的 headline_text，"
                                  "不自己换算万元；要报卡外的数，先用 readonly_compute 算出再加一张指标卡。改好再调一次。"))
        # 每次整体替换上一次；工具返回时不发任何卡片事件，本轮正常跑完才发。返回的就是正文（框架照原样流出），不带格式碎片。
        ctx.staged_cards = cards
        ctx.final_answer = clean_answer
        return clean_answer
    # 没写结论：照第一期，卡片先放候选，模型接着写结论（或继续查账后再出卡）。
    ctx.staged_cards = cards
    ctx.final_answer = ""
    return reply("cards_ready", cards=headlines,
                 message="卡片在答复结束时显示。正文不要再抄表、不逐条复述卡内明细；引用数字只许照抄 headline_text。")


def _stop_when_answered(ctx: BotTurnContext, fc: Any) -> None:
    """出卡工具的 Agno 工具级 post_hook：这次调用带结论且已收下，就让本轮在这里收尾，工具返回的结论当正文发出。

    fc.function 是本轮的工具副本（Agno 每轮 _per_run_copy），改它不影响别的轮。卡片被拒、没写结论都不收尾。"""
    result = getattr(fc, "result", None)
    if not ctx.final_answer or not isinstance(result, str) or result != ctx.final_answer:
        return
    fc.function.stop_after_tool_call = True
    fc.function.show_result = True


def _finalize_result_cards(ctx: BotTurnContext, answer_text: str) -> list[dict[str, Any]]:
    """团队后置钩子里调：候选卡转成本轮要发、要落库的同一份，并核正文里的金额能不能在卡上找到。"""
    if not ctx.staged_cards:
        return []
    mismatch = _text_card_mismatch(answer_text, ctx.staged_cards)
    published = []
    for card in ctx.staged_cards:
        card = dict(card)
        if mismatch:
            # 发现对不上就标出来（防线），不替模型认定哪个对。
            card["notice"] = "正文数字与卡片不一致，以卡片为准" + (f"；{card['notice']}" if card.get("notice") else "")
        published.append(card)
    if mismatch:
        ctx.tool_calls.append({"tool": SHOW_RESULT_CARDS_TOOL, "status": "text_mismatch", "sources": mismatch[:6]})
    ctx.staged_cards = []
    return published


# ---- 只读卡片落库（第二期，终稿 3.2）----
# 为什么：第一期卡片只在流里发，刷新、换设备就没了，正文里“见下表”对不上。用 Agno 团队后置钩子把本轮已核过的只读投影
# 写进运行对象的 metadata，随运行一次落库（运行表没有 metadata 列，它序列化在 run_data 里；不建表不改表）。
# 只存能重看的：卡片单元格文字、来源与筛选说明、取数时刻、单据引用、开页/开单/看原图的引用。不存图片和签名链接、
# 原始工具结果、任何可提交内容；确认卡只留不可提交的存根（所有者 12-13：刷新后旧确认卡不恢复成可点）。
CARD_PROJECTION_VERSION = 1
CARD_PROJECTION_MAX_BYTES = 16 * 1024
_PROJECTION_KEYS = {
    "navigate": ("kind", "view_id", "path", "query", "label"),
    "open_doc": ("kind", "doctype", "name", "label"),
    "show_evidence": ("kind", "doctype", "name", "title", "file_count"),
}


def _card_digest(card: Mapping[str, Any]) -> dict[str, Any]:
    digest = {"kind": "card_digest", "card_id": card.get("card_id"), "title": card.get("title") or "查询结果",
              "headline_text": card.get("headline_text") or "", "source": card.get("source") or {}}
    if card.get("open_view"):
        digest["open_view"] = card["open_view"]
    return digest


def _build_card_projection(ctx: BotTurnContext, published: Sequence[Mapping[str, Any]]) -> dict[str, Any] | None:
    items: list[dict[str, Any]] = []
    for action in ctx.ui_actions:
        keys = _PROJECTION_KEYS.get(str(action.get("kind") or ""))
        if keys:
            items.append({key: action[key] for key in keys if key in action})
    items.extend(dict(card) for card in published)
    created_at = datetime.now(ZoneInfo(SUPERVISOR_TIMEZONE)).strftime("%Y-%m-%d %H:%M")
    for envelope in ctx.confirm_cards:
        card = envelope.get("card") if isinstance(envelope.get("card"), Mapping) else {}
        items.append({"kind": "confirm_stub", "title": str(card.get("title") or "确认卡")[:40], "created_at": created_at})
    if not items:
        return None
    projection = {"v": CARD_PROJECTION_VERSION, "items": items}
    if len(json.dumps(projection, ensure_ascii=False, default=str).encode("utf-8")) > CARD_PROJECTION_MAX_BYTES:
        # 超 16 KiB：卡片只留标题、一句话摘要和可重取的来源引用。
        projection["items"] = [_card_digest(item) if item.get("kind") in {"result_table", "result_metric"} else item
                               for item in items]
    return projection


def _make_card_persist_hook(ctx: BotTurnContext) -> Callable[..., None]:
    def persist_turn_cards(run_output: Any) -> None:
        # 只在本轮生成完正文后跑（Agno：后置钩子 → 落库 → 完成事件）；暂停、报错走不到这里。
        ctx.published_cards = _finalize_result_cards(ctx, str(getattr(run_output, "content", "") or ""))
        projection = _build_card_projection(ctx, ctx.published_cards)
        if projection is not None:
            run_output.metadata = {**(run_output.metadata or {}), "bizhub_cards": projection}

    return persist_turn_cards


async def _invoke_show_erp_attachments(
    ctx: BotTurnContext,
    *,
    doctype: str,
    name: str,
    title: str = "",
) -> str:
    """只读轻展示动作：核实目标单据存在且含真实业务附件后，发出原地看原图事件。"""
    clean_dt = str(doctype or "").strip()
    clean_name = str(name or "").strip()
    if not clean_dt or not _SAFE_DOCTYPE_RE.fullmatch(clean_dt):
        ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": SHOW_ERP_ATTACHMENTS_TOOL, "message": "doctype 格式不合法"}, ensure_ascii=False)
    if not clean_name or len(clean_name) > 140 or any(ord(c) < 32 for c in clean_name):
        ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": SHOW_ERP_ATTACHMENTS_TOOL, "message": "单据号格式不合法"}, ensure_ascii=False)

    read_fn = _reader_for_turn(ctx)

    doc_res = await read_fn("erp_get_document", {"doctype": clean_dt, "name": clean_name})
    doc_obj = doc_res.get("payload") if isinstance(doc_res, Mapping) else None
    if not isinstance(doc_res, Mapping) or doc_res.get("status") == "error" or not isinstance(doc_obj, Mapping):
        msg = str((doc_res or {}).get("message") or f"未找到单据 {clean_dt} {clean_name}")
        ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": SHOW_ERP_ATTACHMENTS_TOOL, "message": msg}, ensure_ascii=False)

    file_res = await _parent_scoped_reader_for_turn(ctx, "File")(
        "erp_list_documents",
        {
            "doctype": "File",
            "filters": {"attached_to_doctype": clean_dt, "attached_to_name": clean_name},
            "fields": ["name", "file_name", "file_url", "is_private", "file_size"],
            "limit": 30,
        },
    )
    if not isinstance(file_res, Mapping) or file_res.get("status") == "error":
        msg = str((file_res or {}).get("message") or "读取单据附件失败")
        ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "error", "sources": []})
        return json.dumps({"status": "error", "tool": SHOW_ERP_ATTACHMENTS_TOOL, "message": msg}, ensure_ascii=False)

    real_files = [
        row for row in (file_res.get("rows") or ())
        if isinstance(row, Mapping) and not _is_internal_noise_file(row)
    ]
    if not real_files:
        ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "empty", "sources": [f"erpnext:{clean_dt}"]})
        return json.dumps({
            "status": "empty",
            "tool": SHOW_ERP_ATTACHMENTS_TOOL,
            "message": "该单据下暂无真实业务附件；若原图挂在关联的发货单、销售单或收款单上，请先用 trace_document_chain 定位挂有附件的单据再调用 show_erp_attachments。",
        }, ensure_ascii=False)

    clean_title = str(title or "").strip()[:80] or f"{clean_name} 原件"
    action = {
        "kind": "show_evidence",
        "doctype": clean_dt,
        "name": clean_name,
        "title": clean_title,
        "file_count": len(real_files),
    }
    _append_ui_action(ctx, action)
    ctx.tool_calls.append({"tool": SHOW_ERP_ATTACHMENTS_TOOL, "status": "ok", "sources": [f"erpnext:{clean_dt}", "erpnext:File"]})
    return json.dumps({
        "status": "ok",
        "tool": SHOW_ERP_ATTACHMENTS_TOOL,
        "action": action,
        "files": [str(f.get("file_name") or "") for f in real_files[:10]],
        "message": f"已在界面原地挂载「{clean_title}」的 {len(real_files)} 份只读原件缩略图。",
    }, ensure_ascii=False)


_CHAT_CREATE_DENIED_DOCTYPES = frozenset({"Bank Transaction"})
async def _precheck_payment_entry_create(
    ctx: BotTurnContext, fields: Mapping[str, Any],
) -> str | None:
    """新建单笔 Payment Entry 硬防呆：核实往来方与收付款科目真实存在、非汇总科目且同属一家公司，严禁填 clearance_date。"""
    if "clearance_date" in fields:
        return "收付款单的银行对账日期（clearance_date）为只读清账栏位，不允许填写。"
    pay_type = str(fields.get("payment_type") or "").strip()
    if pay_type not in {"Receive", "Pay"}:
        return "新建收付款单必须明确 payment_type（Receive 收款 或 Pay 付款）。"
    expected_party_type = "Customer" if pay_type == "Receive" else "Supplier"
    party_type = str(fields.get("party_type") or "").strip()
    party = str(fields.get("party") or "").strip()
    if party_type != expected_party_type or not party:
        return f"{pay_type} 收付款单必须提供匹配的 party_type={expected_party_type} 及真实往来方 party。"
    try:
        paid_amount = float(fields.get("paid_amount"))
    except (TypeError, ValueError):
        paid_amount = 0.0
    if paid_amount <= 0:
        return "新建收付款单必须提供大于 0 的 paid_amount。"
    posting_date = str(fields.get("posting_date") or "").strip()
    if not _SAFE_DATE_RE.fullmatch(posting_date):
        return "新建收付款单必须提供合法过账日期 posting_date（YYYY-MM-DD）。"
    paid_from = str(fields.get("paid_from") or "").strip()
    paid_to = str(fields.get("paid_to") or "").strip()
    if not paid_from or not paid_to or paid_from == paid_to:
        return "新建收付款单必须先查明并同时提供不同的真实科目 paid_from 和 paid_to，禁止盲猜或留空。"

    read_fn = _reader_for_turn(ctx)

    party_res = await read_fn("erp_get_document", {"doctype": party_type, "name": party})
    if not isinstance(party_res, Mapping) or party_res.get("status") == "error" or not isinstance(party_res.get("payload"), Mapping):
        return f"未在账本查到{party_type}「{party}」，请先查明准确往来方主键再出卡。"

    requested_company = str(fields.get("company") or "").strip()
    acc_docs: dict[str, Mapping[str, Any]] = {}
    for field_name, acc_name in (("paid_from", paid_from), ("paid_to", paid_to)):
        res = await read_fn("erp_get_document", {"doctype": "Account", "name": acc_name})
        doc = res.get("payload") if isinstance(res, Mapping) else None
        if not isinstance(res, Mapping) or res.get("status") == "error" or not isinstance(doc, Mapping):
            return f"未在账本查到科目 {field_name}=「{acc_name}」，请先用只读查账确认准确科目名。"
        if int(doc.get("is_group") or 0) == 1:
            return f"科目 {field_name}=「{acc_name}」是汇总科目组，不能直接记账，请改用明细科目。"
        acc_docs[field_name] = doc

    from_company = str(acc_docs["paid_from"].get("company") or "").strip()
    to_company = str(acc_docs["paid_to"].get("company") or "").strip()
    if from_company and to_company and from_company != to_company:
        return f"科目 paid_from（{from_company}）与 paid_to（{to_company}）不属于同一家公司，已拦截跨主体串户。"
    if requested_company and ((from_company and from_company != requested_company) or (to_company and to_company != requested_company)):
        return f"所选科目与 company=「{requested_company}」不一致，请核对该公司名下的收付款科目。"

    from_type = str(acc_docs["paid_from"].get("account_type") or "").strip()
    to_type = str(acc_docs["paid_to"].get("account_type") or "").strip()
    if pay_type == "Receive":
        if to_type not in {"Bank", "Cash"}:
            return f"收款单的收款科目 paid_to（{paid_to}，类型 {to_type or '空'}）必须为明确的银行（Bank）或现金（Cash）科目。"
        if from_type != "Receivable":
            return f"收款单的往来科目 paid_from（{paid_from}，类型 {from_type or '空'}）必须为应收科目（Receivable）。"
        cash_bank_acc, cash_bank_type = paid_to, to_type
    else:
        if from_type not in {"Bank", "Cash"}:
            return f"付款单的付款科目 paid_from（{paid_from}，类型 {from_type or '空'}）必须为明确的银行（Bank）或现金（Cash）科目。"
        if to_type != "Payable":
            return f"付款单的往来科目 paid_to（{paid_to}，类型 {to_type or '空'}）必须为应付科目（Payable）。"
        cash_bank_acc, cash_bank_type = paid_from, from_type

    mode_of_payment = str(fields.get("mode_of_payment") or "").strip()
    if mode_of_payment:
        mop_res = await read_fn("erp_get_document", {"doctype": "Mode of Payment", "name": mode_of_payment})
        mop_doc = mop_res.get("payload") if isinstance(mop_res, Mapping) else None
        if not isinstance(mop_res, Mapping) or mop_res.get("status") == "error" or not isinstance(mop_doc, Mapping):
            return f"未在账本查到结算方式「{mode_of_payment}」，请先核实准确的结算方式名。"
        mop_type = str(mop_doc.get("type") or "").strip()
        if mop_type in {"Bank", "Cash"} and mop_type != cash_bank_type:
            return f"结算方式「{mode_of_payment}」（{mop_type}）与所选资金科目「{cash_bank_acc}」（{cash_bank_type}）类型不一致。"
        target_company = requested_company or from_company or to_company
        mop_accounts = [
            str(row.get("default_account") or "").strip()
            for row in (mop_doc.get("accounts") or ())
            if isinstance(row, Mapping)
            and str(row.get("default_account") or "").strip()
            and (not target_company or str(row.get("company") or "").strip() == target_company)
        ]
        if mop_accounts and cash_bank_acc not in mop_accounts:
            return f"结算方式「{mode_of_payment}」在当前公司配置的默认科目为 {mop_accounts}，与所填资金科目「{cash_bank_acc}」不一致。"
    return None


async def _create_card_field_labels(
    ctx: BotTurnContext, clean_patch: Mapping[str, Any], normalized: Mapping[str, Any],
) -> dict[str, str]:
    """新建确认卡的栏名照单据元数据显示（和总管出表同一套取法），不再手写中文栏名字典。"""
    doctype = str(normalized.get("doctype") or clean_patch.get("doctype") or "")
    raw_fields = normalized.get("fields") if isinstance(normalized.get("fields"), Mapping) else clean_patch.get("fields")
    if not doctype or not isinstance(raw_fields, Mapping):
        return {}
    from backend.kernel.runtime.public import acting_agent
    from backend.modules.platform.operations.public import field_labels

    # 权限同源：元数据和翻译沿用总监只读账号，和出表补查同一条规矩。
    with acting_agent("director_agent"):
        return await field_labels(doctype, [str(key) for key in raw_fields])


def _build_create_card_changes(
    dataset_key: str,
    clean_patch: Mapping[str, Any],
    normalized: Mapping[str, Any],
    labels: Mapping[str, str],
) -> list[dict[str, Any]]:
    if dataset_key == "erpnext.document":
        changes: list[dict[str, Any]] = []
        dt = str(normalized.get("doctype") or clean_patch.get("doctype") or "")
        if dt:
            changes.append({"field": "doctype", "label": "单据类型", "before": None, "after": dt})
        raw_fields = normalized.get("fields") if isinstance(normalized.get("fields"), Mapping) else clean_patch.get("fields")
        if isinstance(raw_fields, Mapping):
            for fk, fv in raw_fields.items():
                changes.append({
                    "field": f"fields.{fk}",
                    "label": str(labels.get(str(fk)) or fk),
                    "before": None,
                    "after": fv,
                })
        raw_tables = normalized.get("tables") if isinstance(normalized.get("tables"), Mapping) else clean_patch.get("tables")
        if isinstance(raw_tables, Mapping):
            for tk, tv in raw_tables.items():
                changes.append({"field": f"tables.{tk}", "label": f"明细（{tk}）", "before": None, "after": tv})
        # 始终明确展示建完是否直接提交（默认 submit=True），绝不隐藏自动提交行为。
        sub = normalized.get("submit")
        if sub is None:
            sub = clean_patch.get("submit")
        changes.append({"field": "submit", "label": "建完即提交", "before": None, "after": True if sub is None else bool(sub)})
        return changes
    return [
        {"field": f, "label": str(labels.get(f) or f), "before": None, "after": normalized.get(f, v)}
        for f, v in clean_patch.items()
    ]


async def _invoke_preview_business_edit_card(
    ctx: BotTurnContext,
    *,
    dataset_key: str,
    row_key: str,
    patch: Mapping[str, Any],
    owner_quote: str,
    create: bool = False,
    advice: str = "",
) -> dict[str, Any]:
    """Run controlled savepoint rehearsal via ``preview_business_edit`` / ``preview_business_edit_create`` and build ConfirmCard v1."""
    clean_dataset = str(dataset_key or "").strip()
    is_create = bool(create)
    clean_row = str(row_key or "").strip()
    clean_quote = str(ctx.user_message or "本人登录会话请求预演，尚未确认").strip()
    if not clean_dataset or not isinstance(patch, Mapping) or not patch:
        return {"status": "rejected", "reason": "invalid_argument", "hint": "需要提供 dataset_key 和非空 patch"}
    if not is_create and not clean_row:
        return {"status": "rejected", "reason": "invalid_argument", "hint": "修改已有记录需要提供 row_key"}
    if is_create and not clean_row:
        dt_hint = str(patch.get("doctype") or clean_dataset).strip().replace(" ", "_")[:40]
        clean_row = f"new:{dt_hint}:{uuid.uuid4().hex[:8]}"
    if len(patch) > CONFIRM_MAX_PATCH_FIELDS:
        return {"status": "rejected", "reason": "too_many_fields", "hint": f"单次改账字段不能超过 {CONFIRM_MAX_PATCH_FIELDS} 个"}
    if not clean_quote or len(clean_quote) > CONFIRM_QUOTE_MAX:
        return {"status": "rejected", "reason": "invalid_owner_quote", "hint": "需要附上用户原话（1~1000 字）"}

    preview_fn, preview_create_fn = ctx.preview_edit_fn, ctx.preview_create_fn
    write_perm_fn, specs_fn = ctx.write_permissions_fn, ctx.dataset_specs_fn
    if (
        (not is_create and preview_fn is None)
        or (is_create and preview_create_fn is None)
        or write_perm_fn is None
        or specs_fn is None
    ):
        from backend.modules.platform.evidence.public import (
            business_edit_write_permissions,
            edit_dataset_specs,
            preview_business_edit,
            preview_business_edit_create,
        )

        preview_fn = preview_fn or preview_business_edit
        preview_create_fn = preview_create_fn or preview_business_edit_create
        write_perm_fn = write_perm_fn or business_edit_write_permissions
        specs_fn = specs_fn or edit_dataset_specs

    required_perms = tuple(write_perm_fn(clean_dataset) or ())
    can_confirm = _claims_have_permissions(ctx.claims, required_perms)
    clean_patch = {str(k): v for k, v in patch.items()}
    # 没有可验证的原生目标时，拒绝读旧值、候选及保存点演练。
    target, _, name = clean_row.partition(":")
    if is_create:
        target, name = str(clean_patch.get("doctype") or ""), ""
    fields = clean_patch.get("fields", clean_patch)
    config = getattr((specs_fn() or {}).get(clean_dataset), "requires_content_digest", False)
    if config and not is_create:
        target, name = "System Settings", "System Settings"
    if (not can_confirm or (clean_dataset != "erpnext.document" and (not config or is_create))
            or not isinstance(fields, Mapping)
            or any(part.get("company", ctx.claims.get("verified_company")) != ctx.claims.get("verified_company")
                   for part in (clean_patch, fields))
            or clean_patch.get("doctype", target) != target
            or not await can_preview_target(ctx, PREVIEW_EDIT_TOOL, target, name, "create" if is_create else "write")):
        return {"status": "rejected", "reason": "permission_denied"}
    if not config:
        from backend.routers.auth import verified_document_change
        if not await verified_document_change(ctx.claims, target, name, clean_patch, create=is_create):
            return {"status": "rejected", "reason": "permission_denied"}
    confirm_reason = f"仅预演，等待本人确认。请求内容为{clean_quote}"[:500]

    if is_create:
        target_dt = str(clean_patch.get("doctype") or "").strip()
        if clean_dataset == "erpnext.document" or target_dt:
            target_fields = clean_patch.get("fields")
            if clean_dataset == "erpnext.document" and (not target_dt or not isinstance(target_fields, Mapping) or not target_fields):
                return {"status": "rejected", "reason": "invalid_argument", "hint": "通用新建需要提供 doctype 和非空 fields"}
            if target_dt in _CHAT_CREATE_DENIED_DOCTYPES:
                return {"status": "rejected", "reason": "doctype_not_supported_in_chat", "hint": f"{target_dt} 暂不支持在总管对话中直接起草新建"}
            if target_dt == "Payment Entry" and isinstance(target_fields, Mapping):
                if err_hint := await _precheck_payment_entry_create(ctx, target_fields):
                    return {"status": "rejected", "reason": "payment_entry_precheck_failed", "hint": err_hint}
        try:
            preview = await preview_create_fn(
                ctx.db,
                dataset_key=clean_dataset,
                row_key=clean_row,
                patch=clean_patch,
                reason=confirm_reason,
                rehearse=can_confirm,
            )
        except Exception as exc:
            detail = getattr(exc, "detail", None) or str(exc)
            return {"status": "rejected", "reason": "create_blocked", "hint": str(detail)}
    else:
        preview = await preview_fn(
            ctx.db, dataset_key=clean_dataset, row_key=clean_row, patch=clean_patch, rehearse_document_edit=can_confirm,
        )

    impacts = list(getattr(preview, "impacts", None) or [])
    block = next((item for item in impacts if getattr(item, "level", "") == "block"), None)
    original_row = dict(getattr(preview, "original_row", None) or {})
    if block is not None or not getattr(preview, "can_apply", False) or not original_row:
        return {
            "status": "rejected",
            "reason": "create_blocked" if is_create else "edit_blocked",
            "code": str(getattr(block, "code", "row_missing")),
            "hint": str(getattr(block, "message", "预演未通过，未生成确认卡")),
        }
    if is_create and not str(original_row.get("create_fingerprint") or "").strip():
        return {"status": "rejected", "reason": "create_blocked", "hint": "缺少新建指纹，未生成确认卡"}

    resolved_dataset = str(getattr(preview, "dataset_key", "") or clean_dataset)
    spec = (specs_fn() or {}).get(resolved_dataset)
    labels = dict(getattr(spec, "field_labels_zh", {}) or {})
    normalized = dict(getattr(preview, "normalized_patch", None) or {})
    if is_create:
        doc_title = str(clean_patch.get("doctype") or getattr(spec, "label_zh", "") or resolved_dataset)
        if resolved_dataset == "erpnext.document":
            labels = await _create_card_field_labels(ctx, clean_patch, normalized)
        card = {
            "card_version": 1,
            "kind": "business_edit",
            "create": True,
            "title": f"新建记录：{doc_title}",
            "dataset_key": resolved_dataset,
            "row_key": clean_row,
            "row_label": f"{doc_title}（新建）",
            "patch": clean_patch,
            "expected_original": original_row,
            "reason": confirm_reason,
            "changes": _build_create_card_changes(resolved_dataset, clean_patch, normalized, labels),
            "warnings": [str(getattr(i, "message", "")) for i in impacts if getattr(i, "level", "") == "warn"],
            "owner_quote": clean_quote,
            "can_confirm": can_confirm,
            **_card_advice(advice),
        }
    else:
        extra_warnings = []
        if clean_dataset == "owner_thresholds":
            if impact_note := ctx.threshold_impacts.get(clean_row):
                extra_warnings.append(impact_note)
        card = {
            "card_version": 1,
            "kind": "business_edit",
            "title": "调整企业自定义厂规" if clean_dataset == "enterprise.agent_manual" else "调整业务阈值" if clean_dataset == "owner_thresholds" else "改已入账记录",
            "dataset_key": clean_dataset,
            "row_key": clean_row,
            "row_label": str(getattr(spec, "label_zh", "") or clean_dataset),
            "patch": clean_patch,
            "expected_original": {**{f: original_row.get(f) for f in clean_patch},
                                  **({"content_digest": original_row["content_digest"]} if config else {})},
            "reason": confirm_reason,
            "changes": [
                {"field": f, "label": str(labels.get(f) or f), "before": original_row.get(f), "after": normalized.get(f, v)}
                for f, v in clean_patch.items()
            ],
            "warnings": [*extra_warnings, *(str(getattr(i, "message", "")) for i in impacts if getattr(i, "level", "") == "warn")],
            "owner_quote": clean_quote,
            "can_confirm": can_confirm,
            **_card_advice(advice),
        }
    envelope = {"action_id": f"confirm-{uuid.uuid4().hex[:12]}", "type": "request_owner_confirmation", "card": card}
    ctx.confirm_cards.append(envelope)
    ctx.tool_calls.append({"tool": PREVIEW_EDIT_TOOL, "status": "ok", "sources": [f"dataset:{clean_dataset}"]})
    return {
        "status": "preview_ready",
        "action_id": envelope["action_id"],
        "can_confirm": can_confirm,
        "create": is_create,
        "card": card,
        "message": (
            "已完成安全壳保存点真试建并生成新建确认卡，等待登录人点击确认后写入账本。"
            if is_create and can_confirm
            else "已生成只读新建预览确认卡（当前账号无提交权限），未写入正式账本。"
            if is_create
            else "已完成安全壳真保存点预演并生成改账确认卡，等待登录人点击确认后提交。"
            if can_confirm
            else "已生成只读改账预览确认卡（当前账号无提交权限），未写入正式账本。"
        ),
    }


async def _invoke_preview_work_item_action_card(
    ctx: BotTurnContext,
    *,
    item_key: str,
    action_id: str,
    owner_quote: str,
    note: str = "",
    advice: str = "",
) -> dict[str, Any]:
    """只读预演待办/关注处理并生成 ``kind='work_item_action'`` 统一确认卡（复用 ``preview_work_item_action``）。"""
    clean_key = str(item_key or "").strip()
    clean_action = str(action_id or "").strip()
    clean_note = str(note or "").strip()
    clean_quote = str(ctx.user_message or "本人登录会话请求预演，尚未确认").strip()
    if not clean_key or not clean_action:
        return {"status": "rejected", "reason": "invalid_argument", "hint": "需要提供 item_key（或 ToDo 编号）与 action_id（如 answer_duty / close / as_is / restore）"}
    if not clean_quote or len(clean_quote) > CONFIRM_QUOTE_MAX:
        return {"status": "rejected", "reason": "invalid_owner_quote", "hint": "需要附上用户原话（1~1000 字）"}

    if not await can_preview_target(ctx, PREVIEW_WORK_ITEM_TOOL, "ToDo", clean_key.removeprefix("duty:"), "write"):
        return {"status": "rejected", "reason": "permission_denied"}
    preview_fn = ctx.preview_work_item_fn
    queue_fn = ctx.read_work_queue_fn
    if preview_fn is None:
        from backend.modules.platform.agent_runtime.public import preview_work_item_action

        preview_fn = preview_work_item_action
    if queue_fn is None:
        from backend.modules.platform.agent_attention.public import read_work_queue

        queue_fn = read_work_queue

    async def _resolve_queue_item_key(raw_key: str) -> tuple[str | None, list[dict[str, Any]]]:
        try:
            queue = await queue_fn(ctx.db)
        except Exception:
            queue = {"items": []}
        items = [row for row in (queue.get("items") or ()) if isinstance(row, Mapping)]
        matches = []
        for row in items:
            ik = str(row.get("item_key") or "")
            src_id = row.get("source_identity") if isinstance(row.get("source_identity"), Mapping) else {}
            ev = ((row.get("retained_context") or {}).get("evidence") or {}) if isinstance(row.get("retained_context"), Mapping) else {}
            subj_keys = {str(s) for s in (row.get("subject_keys") or ()) if s}
            if (
                ik == raw_key
                or ik == f"duty:{raw_key}"
                or str(row.get("source_ref") or "") == raw_key
                or str(src_id.get("todo_key") or "") == raw_key
                or str(src_id.get("duty_event_key") or "") == raw_key
                or str(src_id.get("task_id") or "") == raw_key
                or str(ev.get("todo") or "") == raw_key
                or raw_key in subj_keys
            ):
                matches.append(row)
        if len(matches) == 1:
            return str(matches[0].get("item_key") or raw_key), []
        # 无法唯一绑定本人目标时，不可把其他待办标题和动作列表当作纠错提示。
        return None, []

    resolved_key = clean_key
    preview: Any = None
    if ":" not in clean_key:
        matched_key, candidates = await _resolve_queue_item_key(clean_key)
        if matched_key is None:
            return {
                "status": "rejected",
                "reason": "work_item_not_resolved",
                "hint": f"未能按「{clean_key}」唯一匹配到打开的待办，请从当前队列精确选择 item_key。",
                "candidates": candidates,
            }
        resolved_key = matched_key

    try:
        preview = await preview_fn(ctx.db, item_key=resolved_key, action_id=clean_action, note=clean_note or None)
    except Exception as exc:
        code = str(getattr(exc, "code", "") or "work_item_preview_failed")
        if ":" in clean_key and code in {"work_item_kind_unsupported", "work_item_not_open"}:
            # 兼容值班台独立提问带入的 task_key（如 duty:xxx 对应队列里的 duty:duty:xxx，或 source_ref / subject_keys）。
            matched_key, _candidates = await _resolve_queue_item_key(clean_key)
            if matched_key and matched_key != resolved_key:
                resolved_key = matched_key
                try:
                    preview = await preview_fn(ctx.db, item_key=resolved_key, action_id=clean_action, note=clean_note or None)
                except Exception as retry_exc:
                    code = str(getattr(retry_exc, "code", "") or "work_item_preview_failed")
                    message = str(getattr(retry_exc, "message", "") or str(retry_exc))
                    ctx.tool_calls.append({"tool": PREVIEW_WORK_ITEM_TOOL, "status": "rejected", "sources": []})
                    return {"status": "rejected", "reason": code, "hint": message}
            else:
                message = str(getattr(exc, "message", "") or str(exc))
                ctx.tool_calls.append({"tool": PREVIEW_WORK_ITEM_TOOL, "status": "rejected", "sources": []})
                return {"status": "rejected", "reason": code, "hint": message}
        else:
            message = str(getattr(exc, "message", "") or str(exc))
            ctx.tool_calls.append({"tool": PREVIEW_WORK_ITEM_TOOL, "status": "rejected", "sources": []})
            return {"status": "rejected", "reason": code, "hint": message}

    action = preview.get("action") if isinstance(preview, Mapping) else None
    preview_hash = str((preview or {}).get("preview_hash") or "").strip()
    final_key = str((preview or {}).get("item_key") or resolved_key).strip()
    if not isinstance(action, Mapping) or not preview_hash or not final_key:
        return {"status": "rejected", "reason": "invalid_preview", "hint": "待办预演结果不完整，未生成确认卡"}

    can_confirm = _claims_have_permissions(ctx.claims, ("messages.review",))
    action_label = str(action.get("label") or clean_action).strip()
    card = {
        "card_version": 1,
        "kind": "work_item_action",
        "title": f"待办处理：{action_label}",
        "item_key": final_key,
        "note": clean_note,
        "preview_hash": preview_hash,
        "action": {
            "action_id": str(action.get("action_id") or clean_action),
            "label": action_label,
            "writes": bool(action.get("writes")),
        },
        "changes": list(preview.get("changes") or []),
        "owner_quote": clean_quote,
        "can_confirm": can_confirm,
        **_card_advice(advice),
    }
    envelope = {"action_id": f"confirm-{uuid.uuid4().hex[:12]}", "type": "request_owner_confirmation", "card": card}
    ctx.confirm_cards.append(envelope)
    ctx.tool_calls.append({"tool": PREVIEW_WORK_ITEM_TOOL, "status": "ok", "sources": [f"work_item:{final_key}"]})
    return {
        "status": "preview_ready",
        "action_id": envelope["action_id"],
        "can_confirm": can_confirm,
        "card": card,
        "message": (
            f"已生成「{action_label}」待办确认卡，等待登录人点击确认后写入账本时间线。"
            if can_confirm
            else f"已生成「{action_label}」只读预览确认卡（当前账号无处理权限），未写入任何数据。"
        ),
    }


def build_agno_tools(tool_surface: Sequence[str], turn_ctx: BotTurnContext) -> list[Callable[..., Any]]:
    """Build Agno tool callables strictly from the allowlisted surface."""
    unknown = [name for name in tool_surface if name not in ALLOWED_REALTIME_BOT_TOOLS]
    if unknown:
        raise BotCatalogError(f"disallowed bot tools requested: {', '.join(unknown)}")
    from agno.tools import tool as _agno_tool

    async def erp_search_doctypes(query: str) -> str:
        """只读：按关键词搜索 ERPNext 单据类型（DocType）。"""
        return await _invoke_erp_read(turn_ctx, "erp_search_doctypes", {"query": query})

    async def erp_get_doctype_schema(doctype: str) -> str:
        """只读：查询指定 ERPNext 单据类型的字段结构。"""
        return await _invoke_erp_read(turn_ctx, "erp_get_doctype_schema", {"doctype": doctype})

    async def erp_list_documents(
        doctype: str, filters_json: str = "{}", fields_json: str = "[]", limit: int = 20, order_by: str = "",
    ) -> str:
        """只读：按筛选条件分页列出 ERPNext 单据。"""
        try:
            filters = _parse_json_arg(filters_json, expected_type=(dict, list), field_name="filters_json")
            fields = _parse_json_arg(fields_json, expected_type=list, field_name="fields_json")
        except (ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        params: dict[str, Any] = {"doctype": doctype, "limit": max(1, min(int(limit or 20), 100))}
        if filters:
            params["filters"] = filters
        if fields:
            params["fields"] = fields
        if order_by:
            params["order_by"] = order_by
        return await _invoke_erp_read(turn_ctx, "erp_list_documents", params)

    async def erp_get_document(doctype: str, name: str) -> str:
        """只读：按单据类型与单号读取 ERPNext 单据详情与明细子表。"""
        return await _invoke_erp_read(turn_ctx, "erp_get_document", {"doctype": doctype, "name": name})

    async def erp_count_documents(doctype: str, filters_json: str = "{}") -> str:
        """只读：统计符合条件的 ERPNext 单据数量。"""
        try:
            filters = _parse_json_arg(filters_json, expected_type=(dict, list), field_name="filters_json")
        except (ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        return await _invoke_erp_read(turn_ctx, "erp_count_documents", {"doctype": doctype, **({"filters": filters} if filters else {})})

    async def erp_search_reports(query: str = "", module: str = "", limit: int = 50) -> str:
        """只读：按关键词或模块搜索当前站点已启用的 ERPNext 官方与扩展报表清单（上限 50 条）。"""
        params: dict[str, Any] = {"limit": max(1, min(int(limit or 50), 50))}
        if str(query or "").strip():
            params["query"] = str(query).strip()
        if str(module or "").strip():
            params["module"] = str(module).strip()
        return await _invoke_erp_read(turn_ctx, "erp_search_reports", params)

    async def erp_get_report_meta(report_name: str) -> str:
        """只读：查看指定报表的底层单据类型、报表类型、是否预生成及声明的筛选参数（不熟报表务必先调此工具再跑报表）。"""
        name = str(report_name or "").strip()
        async with turn_ctx.report_locks.setdefault(name, asyncio.Lock()):
            return await _invoke_erp_read(turn_ctx, "erp_get_report_meta", {"report_name": name})

    async def erp_readonly_sql(sql: str) -> str:
        """管理员专属受控只读 SQL（MariaDB/MySQL 语法，仅单条 SELECT/UNION，自动 LIMIT<=200，5 秒超时）：
        用于跨两张及以上主表 JOIN、三源成交额去重、CASE WHEN 分桶或超百行库内聚合统计。
        仅允许查询当前站点已授权的表头主表 ``tab<DocType>``（带空格表名须用反引号，如 `` `tabSales Invoice` ``）；
        明细子表、总账和库存流水不开放，明细行改用 ``erp_call_method`` 的 ``frappe.client.get_list``。"""
        return await _invoke_erp_readonly_sql(turn_ctx, sql)

    async def erp_call_method(method: str, args_json: str = "{}") -> str:
        """只读：调用 ERPNext 白名单只读方法（结果自动按官方元数据翻译中文栏名与状态）。

        - ``frappe.client.get_list``：分组求和/计数（args 传 doctype、fields 如 ``["customer", {"SUM": "grand_total", "as": "total"}, {"COUNT": "name", "as": "cnt"}]``、filters、group_by、order_by、limit_page_length）。
          明细行：查父单时 fields 里写 `` `tabSales Invoice Item`.item_code `` 这类子表栏，一次带出表头和明细；或 doctype 传子表、另传 ``parent`` 为父单据类型。
        - ``frappe.desk.query_report.run``：运行 ERPNext 官方/扩展报表（不熟报表先调 ``erp_get_report_meta`` 看清 filters 再传；默认优先走预生成缓存，禁止按单个炉号/客户循环重跑同一慢报表）。
        - ``frappe.desk.query_report.get_script``、``frappe.client.get_count``、``frappe.client.get_value``；其他方法一律拒放。
        """
        try:
            args = _parse_json_arg(args_json, expected_type=dict, field_name="args_json")
        except (ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"status": "error", "message": str(exc)}, ensure_ascii=False)
        method = str(method or "").strip()
        if method not in {"frappe.desk.query_report.run", "frappe.desk.query_report.get_script"}:
            return await _invoke_erp_read(turn_ctx, "erp_call_method", {"method": method, "args": args})
        report_name = str(args.get("report_name") or "").strip()
        # 同表并发时等上一笔的真实行数，避免并发绕过额度或重复读取定义。不同报表互不等待。
        async with turn_ctx.report_locks.setdefault(report_name, asyncio.Lock()):
            if method == "frappe.desk.query_report.get_script":
                return await _invoke_erp_read(turn_ctx, "erp_call_method", {"method": method, "args": args})
            return await _invoke_report_run(turn_ctx, report_name, args)

    async def trace_document_chain(doctype: str, name: str, max_depth: int = 2) -> str:
        """只读：一次追踪任意 ERPNext 单据的上下游单据（订单/发货/收货/发票/收付款）、真实原件附件与时间线摘要（max_depth 限 1~2）。"""
        return await _invoke_trace_document_chain(turn_ctx, doctype=doctype, name=name, max_depth=max_depth)

    async def open_erp_view(
        view_id: str,
        params_json: str = "{}",
        table_json: str = "",
        label: str = "",
    ) -> str:
        """只读轻展示：在客户端打开指定业务页面并带上真实生效的筛选参数（仅允许使用可见视图目录里的 view_id 与参数）。"""
        return await _invoke_open_erp_view(
            turn_ctx, view_id=view_id, params_json=params_json, table_json=table_json, label=label,
        )

    async def read_view_data(view_id: str, source_id: str = "", params_json: str = "{}", sources_json: str = "") -> str:
        """只读：按业务页面登记的来源取这页的数，和页面上看到的是同一份（view_id 取可见业务页面目录里标了“来源”的页面）。

        - 只传 view_id：列出这页登记的来源（id、标题、报表名、能接的条件）。
        - 再传 source_id 和 params_json（如 ``{"year": 2026}``，只能用该来源列出的条件）：照登记取数，结果带实际用的筛选。
        - 要这页上的几个数：改传 sources_json 一次点名取齐（最多 6 个），如
          ``[{"source_id": "a", "params": {"year": 2026}}, {"source_id": "b", "params": {}}]``；
          各来源分开给状态和 result_index，没取到的照实说，不当 0。与 source_id 二选一。
        问题说的事对得上目录里某页的标题或别名（不管提没提“页面”），这页又标了来源，就先用它，按来源结果里的进度、状态说；
        页面没登记来源或用户明确要换口径，再用报表和单据工具，并说清和页面口径差在哪。
        """
        if str(sources_json or "").strip():
            if str(source_id or "").strip():
                return json.dumps({"status": "error", "tool": READ_VIEW_DATA_TOOL,
                                   "message": "source_id 与 sources_json 二选一。"}, ensure_ascii=False)
            return await _invoke_read_view_sources(turn_ctx, view_id=str(view_id or "").strip(), sources_json=sources_json)
        return await _invoke_read_view_data(turn_ctx, view_id=view_id, source_id=source_id, params_json=params_json)

    async def show_result_cards(cards_json: str, answer: str = "") -> str:
        """只读轻展示：把本轮已查到的结果按编号画成只读卡片，显示在正文下方（最多 3 张）。

        ``cards_json`` 如 ``[{"result_index": 2, "kind": "table", "title": "本月销售单", "columns": ["客户", "日期", "金额"]},
        {"result_index": 3, "kind": "metric", "title": "本月合计", "fields": ["合计"]}]``：
        - result_index 是本轮查账结果的编号；columns／fields 只能挑该结果里的中文栏名（最多 5 个）；
        - 指标卡（metric）只接单行汇总结果（一个数或一小段字），或写 ``compute_index``（readonly_compute 按查账结果编号算出的结果）配 fields；
          一串编号（炉号、单号）放表格卡，不放指标卡；
        - 用户问单个货品或单个客户时，严禁把未筛选的全公司多行大表直接贴成卡片，应先用 ``readonly_compute`` 绑定查账序号抽出目标对象后再出单品指标卡或单品分月表；
        - ``answer``：查完了就把给老板看的大白话结论写在这里（一句结论，口径、未证实项另起一行），卡片合格就直接作为本轮答复发出、
          不用再写正文；金额照抄查账结果原值，不换算万元，不抄表。还要接着查账就不写 answer。
        - 再调一次会整体替换上一次；结果空、出错的不出卡。
        """
        return await _invoke_show_result_cards(turn_ctx, cards_json=cards_json, answer=answer)

    def stop_when_answered(fc: Any) -> None:
        _stop_when_answered(turn_ctx, fc)

    async def show_erp_attachments(doctype: str, name: str, title: str = "") -> str:
        """只读轻展示：核实指定单据存在真实业务附件后，在对话回复下方原地渲染只读原件缩略图并支持放大查看。"""
        return await _invoke_show_erp_attachments(turn_ctx, doctype=doctype, name=name, title=title)

    async def readonly_compute(
        code: str,
        input_result_indexes_json: str = "[]",
        data_json: str = "",
    ) -> str:
        """隔离只读精确计算器：对已查得的 ERPNext 结果（按 result_index）或传入的 JSON 数据做求和、差额、均值、占比或分组汇总，严禁心算。

        - 引用本轮 ERP 查账结果：传 input_result_indexes_json（如 "[1]"），代码里 data 为对应结果列表（data[0]["rows"] 为原始行）。
        - 直接传数据：传 data_json（合法 JSON 数组或对象），代码里 data 为该解析后的数据。
        - 沙盒要求：建议将最终结果赋给 result（也可直接 print 输出兜底）；无需 import（禁止 import/open/双下划线/format），已预注入 lambda、Decimal（ROUND_HALF_UP/ROUND_HALF_EVEN）、date/datetime/timedelta、Counter/defaultdict、ceil/floor/sqrt/mean/median 及 isinstance/单参 type/map/filter/sorted/sum 等标准纯计算能力。
        """
        return await _invoke_readonly_compute(
            turn_ctx,
            code=code,
            input_result_indexes_json=input_result_indexes_json,
            data_json=data_json,
        )

    async def preview_business_edit_card(
        dataset_key: str,
        row_key: str,
        patch_json: str,
        create: bool = False,
        advice: str = "",
    ) -> str:
        """受控改账与新建预演：走通用单据安全壳（erpnext.document）保存点真预演并生成确认卡（绝不静默落账）。

        - advice：一句话写你建议批不批、为什么（120 字内，只显示在卡上给本人看，不影响执行）。

        - 修改已有单据：传 create=false，row_key 写「单据类型:单号」，patch_json 写 {"fields": {...}, "rows": [...]}。
        - 新建单据/价目表/三主档/收付款：传 create=true，row_key 可留空，dataset_key="erpnext.document"，patch_json 写 {"doctype": "...", "fields": {...}, "tables": {...}, "submit": true/false}。
        - 新建 Payment Entry 前必须先查明真实往来方与收付款科目（paid_from/paid_to），严禁填 clearance_date。
        """
        try:
            patch = _parse_json_arg(patch_json, expected_type=dict, field_name="patch_json")
        except (ValueError, json.JSONDecodeError) as exc:
            return json.dumps({"status": "rejected", "reason": "invalid_patch_json", "hint": str(exc)}, ensure_ascii=False)
        payload = await _invoke_preview_business_edit_card(
            turn_ctx, dataset_key=dataset_key, row_key=row_key, patch=patch, owner_quote="", create=create,
            advice=advice,
        )
        return json.dumps(payload, ensure_ascii=False, default=str)

    async def preview_work_item_action_card(
        item_key: str,
        action_id: str,
        note: str = "",
        advice: str = "",
    ) -> str:
        """待办/关注处理预演：复用到统一待办处理安全壳生成确认卡（支持 answer_duty 答复值班台、close 带原因关关注、as_is/restore/handoff 等），绝不静默提交。
        advice：一句话写你建议批不批、为什么（120 字内，只显示在卡上给本人看，不影响执行）。"""
        payload = await _invoke_preview_work_item_action_card(
            turn_ctx, item_key=item_key, action_id=action_id, owner_quote="", note=note, advice=advice,
        )
        return json.dumps(payload, ensure_ascii=False, default=str)

    async def preview_threshold_impact(
        threshold_key: str,
        new_value: float,
        module_id: str = "",
    ) -> str:
        """只读：调业务阈值前的 8 秒有界历史影响预演（限近 120 天、先算受影响单数再抽最多 5 条真单样例，绝不写库）。"""
        if not await can_preview_target(turn_ctx, PREVIEW_THRESHOLD_TOOL, "System Settings", "System Settings", "write"):
            return json.dumps({"status": "rejected", "reason": "permission_denied"})
        fn = turn_ctx.preview_threshold_impact_fn
        if fn is None:
            from backend.modules.platform.operations.public import preview_threshold_impact as _preview_threshold_impact

            fn = _preview_threshold_impact
        payload = await fn(
            threshold_key,
            new_value,
            module_id=module_id,
            erp_read_fn=_reader_for_turn(turn_ctx),
        )
        status = str(payload.get("status") or "ok") if isinstance(payload, Mapping) else "error"
        if isinstance(payload, Mapping) and payload.get("row_key") and payload.get("impact_summary"):
            turn_ctx.threshold_impacts[str(payload["row_key"])] = str(payload["impact_summary"])
        turn_ctx.tool_calls.append({
            "tool": PREVIEW_THRESHOLD_TOOL,
            "status": status,
            "sources": [f"threshold:{payload.get('row_key')}" if isinstance(payload, Mapping) and payload.get("row_key") else "threshold"],
        })
        return json.dumps(payload, ensure_ascii=False, default=str)

    async def read_team_board() -> str:
        """只读：读单员和值班台现在怎样——上次成功、最后回报、积压几件、手上哪件、为什么停、今天用量和上限。

        过期的会标出来，没回报的写“尚无回报”，读不到的栏是空（不是零）。要暂停或恢复值班、交值班台查、
        带提示重读某件，用 preview_work_item_action_card 出确认卡（值班开关的 item_key 是 control:duty-desk）。"""
        from backend.modules.platform.operations.public import team_job_board

        board = await team_job_board(turn_ctx.db, turn_ctx.claims)
        turn_ctx.tool_calls.append({"tool": READ_TEAM_BOARD_TOOL, "status": "ok", "sources": ["team_board"]})
        return json.dumps(board, ensure_ascii=False, default=str)

    registry: dict[str, Callable[..., Any]] = {
        "erp_search_doctypes": erp_search_doctypes,
        "erp_get_doctype_schema": erp_get_doctype_schema,
        "erp_list_documents": erp_list_documents,
        "erp_get_document": erp_get_document,
        "erp_count_documents": erp_count_documents,
        "erp_call_method": erp_call_method,
        "erp_search_reports": erp_search_reports,
        "erp_get_report_meta": erp_get_report_meta,
        ERP_READONLY_SQL_TOOL: erp_readonly_sql,
        READONLY_COMPUTE_TOOL: readonly_compute,
        TRACE_DOCUMENT_CHAIN_TOOL: trace_document_chain,
        OPEN_ERP_VIEW_TOOL: open_erp_view,
        READ_VIEW_DATA_TOOL: read_view_data,
        SHOW_ERP_ATTACHMENTS_TOOL: show_erp_attachments,
        # Agno 原生工具级 post_hook：带结论且收下时本轮在出卡这一步收尾（见 _stop_when_answered）。
        SHOW_RESULT_CARDS_TOOL: _agno_tool(post_hook=stop_when_answered)(show_result_cards),
        PREVIEW_EDIT_TOOL: preview_business_edit_card,
        PREVIEW_WORK_ITEM_TOOL: preview_work_item_action_card,
        PREVIEW_THRESHOLD_TOOL: preview_threshold_impact,
        READ_TEAM_BOARD_TOOL: read_team_board,
    }
    can_sql = _can_use_readonly_sql(turn_ctx)
    selected: list[str] = []
    for name in tool_surface:
        if name in (PREVIEW_EDIT_TOOL, PREVIEW_WORK_ITEM_TOOL, PREVIEW_THRESHOLD_TOOL) and not can_preview_tool(turn_ctx.claims, name):
            continue
        if name == ERP_READONLY_SQL_TOOL and not can_sql:
            continue
        if name == SHOW_RESULT_CARDS_TOOL and RESULT_CARDS_CAP not in turn_ctx.client_caps:
            # 只给声明了卡片能力的网页；企业微信、后台任务、对外工具口没有卡片，照旧出完整文字。
            continue
        selected.append(name)
    if can_sql and "erp_call_method" in selected and ERP_READONLY_SQL_TOOL not in selected:
        selected.append(ERP_READONLY_SQL_TOOL)
    return [registry[name] for name in selected]


def _format_todo_context(todo_context: Mapping[str, Any] | None) -> str:
    if not isinstance(todo_context, Mapping) or not todo_context:
        return ""
    lines = ["## 当前关联待办上下文（仅作本轮只读参考）"]
    for key, label in (
        ("todo_name", "待办编号"), ("task_key", "事项键"), ("module_label", "所属模块"),
        ("title", "标题"), ("reference_type", "关联单据类型"), ("reference_name", "关联单号"), ("summary", "摘要"),
    ):
        if val := str(todo_context.get(key) or "").strip():
            lines.append(f"- {label}：{val}")
    return "\n".join(lines) if len(lines) > 1 else ""


def _load_bot_skills(bot_id: str, *, skills_dir: Path | None = None) -> Any:
    """按岗位加载 Agno 3.3.2 原生按需技能目录（LocalSkills + validate=True）。"""
    from agno.skills import Skills
    from agno.skills.loaders.local import LocalSkills

    root = (skills_dir or DEFAULT_SKILLS_DIR).resolve()
    if not root.is_dir():
        return None
    wanted = BOT_SKILL_NAMES.get(bot_id)
    loaders = []
    if wanted:
        for skill_name in wanted:
            candidate = root / skill_name
            if (candidate / "SKILL.md").is_file():
                loaders.append(LocalSkills(str(candidate), validate=True))
    else:
        loaders.append(LocalSkills(str(root), validate=True))
    if not loaders:
        return None
    return Skills(loaders=loaders)


def _build_auxiliary_fast_model(fallback_model: Any, *, use_fallback_only: bool = False) -> Any:
    """为工具结果压缩与长会话摘要构建低价无思考快模型（有 DeepSeek Key 用 deepseek-v4-flash + none，否则回退主模型）。"""
    if use_fallback_only:
        return fallback_model
    from backend.config import settings

    ds_key = str(settings.deepseek_api_key or "").strip()
    if not ds_key:
        return fallback_model
    ds_model = str(settings.supervisor_deepseek_model or "deepseek-v4-flash").strip() or "deepseek-v4-flash"
    ds_base = str(settings.deepseek_base_url or PROVIDER_DEFAULT_BASE_URLS["deepseek"]).strip()
    return build_agno_model(
        BotModelConfig(
            provider="deepseek",
            model=ds_model,
            base_url=ds_base,
            api_key=ds_key,
            timeout_seconds=30.0,
            reasoning_effort="none",
            model_api="chat_completions",
        )
    )


def _tool_compression_allowed() -> bool:
    """允许 Agno 在上下文超阈值时自动压缩冗长工具结果。"""
    return True


def _build_compression_manager(aux_model: Any) -> Any:
    """Agno 3.3.2 原生大工具结果压缩器：仅在上下文超阈值时压缩冗长工具返回，绝不截断 turn_ctx.erp_results 原始行。"""
    from agno.compression.manager import CompressionManager

    return CompressionManager(
        model=aux_model,
        compress_tool_results=True,
        compress_token_limit=None,
        compress_tool_results_limit=TOOL_COMPRESSION_RESULT_LIMIT,
        compress_tool_call_instructions=TOOL_COMPRESSION_INSTRUCTIONS,
    )


def _build_session_summary_manager(aux_model: Any) -> Any:
    """Agno 3.3.2 原生会话摘要器：只归纳主题与待跟进项，绝不编造未核实业务数字。"""
    from agno.session.summary import SessionSummaryManager

    return SessionSummaryManager(
        model=aux_model,
        session_summary_prompt=SESSION_SUMMARY_PROMPT_ZH,
        last_n_runs=SESSION_SUMMARY_LAST_N_RUNS,
    )


def _sanitize_page_context(raw: Mapping[str, Any] | None) -> dict[str, Any]:
    if not isinstance(raw, Mapping) or not raw:
        return {}
    clean: dict[str, Any] = {}
    for key, val in list(raw.items())[:10]:
        k = str(key or "").strip()[:48]
        if not k:
            continue
        if isinstance(val, (str, int, float, bool)):
            clean[k] = val[:200] if isinstance(val, str) else val
        elif isinstance(val, Mapping):
            clean[k] = {
                str(sk)[:32]: (sv[:120] if isinstance(sv, str) else sv)
                for sk, sv in list(val.items())[:8]
                if isinstance(sv, (str, int, float, bool))
            }
    return clean


def _build_runtime_dependencies(
    claims: Mapping[str, Any],
    *,
    page_context: Mapping[str, Any] | None = None,
    todo_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """构建服务端可信运行时结构化依赖，经 Agno 原生 dependencies + add_dependencies_to_context 注入。"""
    from backend.config import settings

    is_readonly = claims.get("read_only") is True or (
        str(claims.get("role") or "").strip().lower() != "admin"
        and not _claims_have_permissions(claims, ("alerts.write",))
    )
    user_label = str(
        claims.get("account_name") or claims.get("erpnext_user") or claims.get("sub") or "anonymous"
    ).strip()[:96]
    enterprise_name = str(settings.erpnext_company or settings.app_title or "BizHub BOS").strip()[:96]
    deps: dict[str, Any] = {
        "current_user": user_label,
        "access_level": (
            "只读查看账号（仅可查账，严禁起草改账或写操作确认卡）"
            if is_readonly
            else "管理员账号（可查账并起草改账确认卡，须本人点确认后提交）"
        ),
        "can_preview_write": not is_readonly,
        "enterprise_name": enterprise_name,
    }
    if clean_page := _sanitize_page_context(page_context):
        deps["current_page_context"] = clean_page
    if isinstance(todo_context, Mapping) and todo_context:
        todo_clean = {
            key: str(todo_context.get(key) or "").strip()[:200]
            for key in ("todo_name", "task_key", "module_label", "title", "reference_type", "reference_name", "summary")
            if str(todo_context.get(key) or "").strip()
        }
        if todo_clean:
            deps["attached_todo"] = todo_clean
    return deps


def build_supervisor_team(
    *,
    team_type: type | None = None,
    model: Any = None,
    model_resolver: Callable[[BotSpec], Any] | None = None,
    turn_ctx: BotTurnContext,
    session_db: Any,
    catalog: BotCatalog | None = None,
    site_context: str = "",
    enterprise_rules: Sequence[str] = (),
    custom_glossary: str = "",
    todo_context: Mapping[str, Any] | None = None,
    page_context: Mapping[str, Any] | None = None,
    include_ui_views: bool = False,
    skills_dir: Path | None = None,
    auxiliary_model: Any = None,
    enable_session_summaries: bool = False,
    search_past_sessions: bool = True,
    time_in_dependencies: bool = False,
    post_hooks: Sequence[Callable[..., Any]] = (),
) -> Any:
    """保留 Team 会话类型，历史对话无需迁移。"""
    from agno.team import Team
    from agno.team.mode import TeamMode

    active_catalog = catalog or load_bot_catalog()
    leader_spec = active_catalog.leader()
    if leader_spec.allow_write_apply:
        raise BotCatalogError("leader bot cannot enable allow_write_apply")

    def _pick_model(spec: BotSpec) -> Any:
        if model_resolver is not None:
            return model_resolver(spec)
        if model is not None:
            return model
        return build_routed_bot_model(spec)

    leader_model = _pick_model(leader_spec)
    aux_model = (
        auxiliary_model
        if auxiliary_model is not None
        else _build_auxiliary_fast_model(leader_model, use_fallback_only=(model is not None))
    )
    runtime_deps = _build_runtime_dependencies(
        turn_ctx.claims,
        page_context=page_context,
        todo_context=todo_context,
    )
    if time_in_dependencies:
        # 网页总管：当前北京时间（到分）放进本轮依赖块（拼在用户消息末尾），系统消息里不再带秒级时间。
        # 为什么：秒级时间每问都变，排在说明书后面，打断它之后整段前缀的缓存复用（终稿 2.2）；
        # 依赖块展示时已被 _ADDITIONAL_CONTEXT_BLOCK_RE 剥掉。共用常量 SUPERVISOR_DATETIME_FORMAT 不动（别的入口还在用）。
        runtime_deps["current_time"] = datetime.now(ZoneInfo(SUPERVISOR_TIMEZONE)).strftime(
            "%Y-%m-%d %H:%M (%A, UTC+8)")
    compress_tools = _tool_compression_allowed()
    compression_manager = _build_compression_manager(aux_model) if compress_tools else None
    # Agno 流结束前会等待摘要模型。日常追问用近期原文和历史搜索，不传摘要器。
    summary_manager = _build_session_summary_manager(aux_model) if enable_session_summaries else None

    extra_rules = list(enterprise_rules)
    if custom_glossary:
        from backend.modules.platform.operations.public import extract_custom_glossary

        if cleaned_glossary := extract_custom_glossary({"customGlossary": custom_glossary}):
            extra_rules.append("### 当前企业专有术语与口径说明（仅作只读问答释义参考）\n" + cleaned_glossary)
    if _is_admin_own_session(turn_ctx):
        extra_rules.append(_MESSAGE_ORIGINALS_PROMPT)
    if include_ui_views:
        if views_snippet := _format_visible_views_prompt(_visible_views_for_claims(turn_ctx)):
            extra_rules.append(views_snippet)

    return (team_type or Team)(
        id=TEAM_ID,
        name=leader_spec.name_zh,
        role=leader_spec.description_zh,
        mode=TeamMode.coordinate,
        model=leader_model,
        members=[],
        instructions=compose_bot_instructions(leader_spec, site_context=site_context, enterprise_rules=extra_rules),
        tools=build_agno_tools(leader_spec.tool_surface, turn_ctx),
        skills=_load_bot_skills(leader_spec.id, skills_dir=skills_dir),
        db=session_db,
        compress_tool_results=compress_tools,
        compression_manager=compression_manager,
        enable_session_summaries=enable_session_summaries,
        add_session_summary_to_context=enable_session_summaries,
        session_summary_manager=summary_manager,
        search_past_sessions=search_past_sessions,
        num_past_sessions_to_search=PAST_SESSIONS_SEARCH_LIMIT,
        dependencies=runtime_deps,
        add_dependencies_to_context=True,
        max_iterations=TEAM_MAX_ITERATIONS,
        add_history_to_context=True,
        num_history_runs=DEFAULT_HISTORY_RUNS,
        add_datetime_to_context=not time_in_dependencies,
        timezone_identifier=SUPERVISOR_TIMEZONE,
        datetime_format=SUPERVISOR_DATETIME_FORMAT,
        tool_call_limit=LEADER_TOOL_CALL_LIMIT,
        max_tool_calls_from_history=MAX_HISTORY_TOOL_CALLS,
        enable_agentic_memory=False,
        learning=None,
        markdown=True,
        telemetry=False,
        post_hooks=list(post_hooks) or None,
    )


def _public_tool_args(raw: str) -> str:
    """Agno 每次传完整参数。只放行短名称，不转发过滤条件、原文、计算代码或查询语句。"""
    try:
        args = _parse_json_arg(raw, expected_type=dict, field_name="tool_args")
        if "args_json" in args:
            args = _parse_json_arg(args["args_json"], expected_type=dict, field_name="args_json")
    except (ValueError, RecursionError):
        return "{}"
    return json.dumps({
        key: value for key in ("doctype", "report_name")
        if isinstance(value := args.get(key), str)
        and re.fullmatch(r"[一-鿿A-Za-z][一-鿿A-Za-z ()（）·-]{0,47}", value)
        and not re.search(r"(?i)select|from |where |token|secret|password|bearer|api.?key|密钥|密码", value)
    }, ensure_ascii=False)


_PRIVATE_REASONING = re.compile(
    r"(?<![a-z])(?:select|from|where|join|bearer|token|password|secret|cookie|authorization)(?![a-z])"
    r"|api[\s_-]?key|sk-|密码|密钥|口令|令牌|凭据|[{}\[\]`]|[A-Za-z0-9_-]{32,}",
    re.IGNORECASE,
)


async def _track_run_outcome(stream: Any, ctx: BotTurnContext) -> AsyncIterator[Any]:
    """只认本轮真正跑完：见到团队完成事件、且之前没有报错、取消、暂停，才允许发结果卡（终稿 2.4.2）。"""
    from agno.run.team import TeamRunEvent

    failed = False
    async with aclosing(stream):
        async for chunk in stream:
            event = getattr(chunk, "event", None)
            if event in (TeamRunEvent.run_error, TeamRunEvent.run_cancelled, TeamRunEvent.run_paused):
                failed = True
                ctx.run_completed = False
            elif event == TeamRunEvent.run_completed and not failed:
                ctx.run_completed = True
            yield chunk


async def _supervisor_chunks(stream: Any) -> AsyncIterator[Any]:
    """Agno 3.3.2 的空成员 Team 把增量放在 RunContent，交还原生处理器生成五种 AG-UI 事件。"""
    from agno.run.team import ReasoningCompletedEvent, ReasoningContentDeltaEvent, RunErrorEvent, TeamRunEvent
    from backend.modules.platform.operations.public import redact_text

    pending = ""
    thinking = False
    hidden = False
    async with aclosing(stream):
        async for chunk in stream:
            is_content = chunk.event == TeamRunEvent.run_content
            delta = chunk.reasoning_content if is_content or chunk.event == TeamRunEvent.reasoning_content_delta else None
            # 按短句处理，敏感块可能跨帧、跨行；一旦命中，本段剩余内容都留在服务端。
            if not hidden:
                pending += delta or ""
            more = bool(delta and not getattr(chunk, "content", None))
            if pending:
                # 英文按标点后空白分句，避免整段等到工具调用才显示，也不拆小数、域名或跨行参数。
                parts = re.split(r"(?<=[，。！？；])|(?<=[,.!?;])(?=\s)", pending) if len(pending) <= 512 else [pending, ""]
                pending = parts.pop() if more else ""
                for part in parts:
                    if not part.strip():
                        continue
                    thinking = True
                    if len(part) > 512 or _PRIVATE_REASONING.search(part):
                        pending = ""
                        hidden = True
                        yield ReasoningContentDeltaEvent(reasoning_content="（已隐藏内部参数）")
                        break
                    clean, _ = redact_text(part, terms=set())
                    yield ReasoningContentDeltaEvent(reasoning_content=re.sub(r"\[REDACTED_[A-Z]+\]", "（已隐藏）", clean))
            if more:
                continue
            hidden = False
            if thinking:
                yield ReasoningCompletedEvent()
                thinking = False
            # 取消后 Agno 还会发 completed，必须先终止，否则官方转换器会把半截回复当成成功。
            if chunk.event == TeamRunEvent.run_cancelled:
                yield RunErrorEvent(content="答复已中断", error_type="cancelled")
                return
            if is_content and not chunk.content:
                continue
            yield chunk


async def stream_supervisor_agui(
    run_input: Any,
    *,
    claims: Mapping[str, Any],
    db: Any = None,
    model_config: BotModelConfig | None = None,
    model_override: Any = None,
    session_db_override: Any = None,
    catalog: BotCatalog | None = None,
    site_context: str | None = None,
    enterprise_rules: Sequence[str] = (),
    erp_read_fn: Callable[[str, dict[str, Any]], Awaitable[dict[str, Any]]] | None = None,
    preview_edit_fn: Callable[..., Awaitable[Any]] | None = None,
    write_permissions_fn: Callable[[str], tuple[str, ...]] | None = None,
    dataset_specs_fn: Callable[[], Mapping[str, Any]] | None = None,
    model_choice: tuple[str, str] | None = None,
) -> AsyncIterator[str]:
    """Stream official AG-UI SSE frames via Agno's ``run_entity`` + ``EventEncoder``.

    ``model_choice``：老板、管理员本人这一问选的（型号, 思考档），只由入口按白名单核过后传入
    （见 ``resolve_supervisor_model_choice``）；不传就走设备间默认。"""
    from ag_ui.core import CustomEvent, EventType, RunErrorEvent
    from ag_ui.encoder import EventEncoder
    from agno.os.interfaces.agui.input import extract_context, extract_user_input
    from agno.os.interfaces.agui.router import run_entity
    from agno.team import Team
    from backend.modules.platform.agent_runtime.public import agent_activity

    active_catalog = catalog or load_bot_catalog()
    leader_spec = active_catalog.leader()
    user_id = resolve_user_id(claims)
    forwarded = run_input.forwarded_props if isinstance(getattr(run_input, "forwarded_props", None), Mapping) else {}
    session_id = resolve_session_id(
        user_id,
        requested_thread_id=getattr(run_input, "thread_id", None),
        session_window=forwarded.get("session_window") if isinstance(forwarded.get("session_window"), str) else None,
    )
    todo_context = forwarded.get("todo_context") if isinstance(forwarded.get("todo_context"), Mapping) else None
    client_page_ctx: dict[str, Any] = {}
    if extracted_ctx := extract_context(getattr(run_input, "context", None)):
        client_page_ctx.update(extracted_ctx)
    if isinstance(forwarded.get("page_context"), Mapping):
        client_page_ctx.update(forwarded["page_context"])

    if site_context is None:
        loaded_site, loaded_rules = await load_site_readonly_context()
        resolved_site = loaded_site
        resolved_rules = tuple(enterprise_rules) or loaded_rules
    else:
        resolved_site, resolved_rules = site_context, tuple(enterprise_rules)

    # 强安全防线（#4164）：始终严格忽略 forwarded_props 内的 provider/model/reasoning_effort，
    # 仅认服务端设备间路由（或受控内部 Python 调用显式传入的 model_config/model_override）。
    # 老板、管理员换模型只经入口核过白名单的 model_choice 进来（选项编号换成的型号），页面原文一律不认。
    resolver: Callable[[BotSpec], Any] | None = None
    if model_override is None:
        # 一人一个粘连键（站点＋账号的摘要，不含账号原文）：同一人换窗口、隔几分钟再问也落到同一上游账号，
        # 说明书前段能复用缓存；不同人键不同。
        from backend.config import settings
        from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

        sticky_key = "bizhub-supervisor-" + hashlib.sha256(
            f"{settings.erpnext_site or ''}\0{user_id}".encode("utf-8")).hexdigest()[:24]
        chosen_config, chosen_fallback = model_config, None
        if model_choice is not None and model_config is None:
            chosen_id, chosen_effort = model_choice
            chosen_config = _routed_model_config(chosen_id, chosen_effort or None)
            if chosen_config is None:
                raise BotRuntimeConfigError("所选模型的渠道没有配好钥匙")
            # 备用照设备间的配（按量备用仍受每天 5 美元上限管，见 per_use_fallback_allowed），和所选相同就不设。
            fallback_id = str(routing.effective_route("supervisor").get("fallback_model") or "").strip()
            if fallback_id and fallback_id != chosen_id:
                chosen_fallback = _routed_model_config(fallback_id, chosen_effort or None)
            # 换了型号就换一把粘连键：缓存和加密思考都跟着型号走，不和默认模型那条混。
            sticky_key += "-" + hashlib.sha256(chosen_id.encode("utf-8")).hexdigest()[:8]
        resolver = lambda spec: build_routed_bot_model(
            spec, model_config=chosen_config, fallback_config=chosen_fallback, session_key=sticky_key)

    user_text = str(extract_user_input(run_input.messages or []) or "").strip()
    raw_caps = forwarded.get("client_caps")
    client_caps = frozenset(cap for cap in raw_caps if cap == RESULT_CARDS_CAP) if isinstance(raw_caps, list) else frozenset()
    views_loader, session_glossary = await _load_turn_session_projection(claims)
    turn_ctx = BotTurnContext(
        db=db,
        claims=dict(claims),
        user_message=user_text,
        client_caps=client_caps,
        erp_read_fn=erp_read_fn,
        preview_edit_fn=preview_edit_fn,
        write_permissions_fn=write_permissions_fn,
        dataset_specs_fn=dataset_specs_fn,
        views_loader_fn=views_loader,
    )

    session_db = session_db_override or open_team_db()
    # 清空 run_input.context 与 state：防止客户端覆盖服务端可信 dependencies，并关闭无用的 AG-UI state delta 计算（避免缺可选包 jsonpatch 刷警告）。
    bound_input = run_input.model_copy(update={
        "thread_id": session_id,
        # 运行号一律服务端生成，客户端号只作传输关联（终稿 3.2 第 1 点）。为什么：Agno 落库按运行号整行更新且不核会话，
        # 用客户端号会让别人重放的号覆盖这一行；AG-UI 官方客户端只核事件顺序、不核运行号是否等于它自己发的号。
        "run_id": str(uuid.uuid4()),
        "context": [],
        "state": None,
    })

    class StreamingTeam(Team):
        def arun(self, *args: Any, **kwargs: Any) -> AsyncIterator[Any]:
            return _supervisor_chunks(_track_run_outcome(super().arun(*args, **kwargs), turn_ctx))

    team = build_supervisor_team(
        team_type=StreamingTeam,
        model=model_override,
        model_resolver=resolver,
        turn_ctx=turn_ctx,
        session_db=session_db,
        catalog=active_catalog,
        site_context=resolved_site,
        enterprise_rules=resolved_rules,
        custom_glossary=session_glossary,
        todo_context=todo_context,
        page_context=client_page_ctx or None,
        include_ui_views=True,
        time_in_dependencies=True,
        post_hooks=[_make_card_persist_hook(turn_ctx)],
    )

    encoder = EventEncoder()
    announced_reasoning: bool | None = None
    emitted_cards = 0
    emitted_ui_actions = 0
    summary_text = user_text[:24] + ("…" if len(user_text) > 24 else "") if user_text else "统筹答复"
    async with agent_activity.working(
        leader_spec.id,
        f"正在处理：{summary_text}",
        ("理解问题", "查账汇总", "整理答复"),
    ) as activity:
        async for event in run_entity(team, bound_input, user_id=user_id):
            ev_type = getattr(event, "type", None)
            if ev_type == EventType.RAW:
                continue
            # 目录打开后可能换了模型，也可能在首段输出前转备用。只同步展示能力，不动模型消息。
            capability = getattr(team.model, "chinese_reasoning", None)
            if capability is not None and capability != announced_reasoning:
                announced_reasoning = capability
                yield encoder.encode(CustomEvent(
                    type=EventType.CUSTOM, name="bizhub_model_capabilities", value={"chinese_reasoning": capability},
                ))
            if ev_type == EventType.RUN_ERROR:
                code = "cancelled" if event.code == "cancelled" else None
                event = RunErrorEvent(type=ev_type, code=code, message="答复已中断" if code else "总管这次没答上，请稍后重试。")
            elif ev_type == EventType.TOOL_CALL_ARGS:
                event = event.model_copy(update={"delta": _public_tool_args(event.delta)})
            elif ev_type == EventType.TOOL_CALL_RESULT:
                # 工具原始资料留给模型，客户端只按调用号收口。
                event = event.model_copy(update={"content": "{}"})
            elif ev_type == EventType.TOOL_CALL_START:
                activity.step(1)
            elif ev_type == EventType.TEXT_MESSAGE_CONTENT:
                activity.step(2)
            elif ev_type == EventType.RUN_FINISHED:
                # 结果卡只在这里、本轮正常跑完时一次发出；不在 TEXT_MESSAGE_START 发（框架会在工具调用前合成空的开始事件）。
                # 发的就是团队后置钩子落库的那一份（同一个 card_id）；没见到团队完成事件就不发。
                for card in turn_ctx.published_cards if turn_ctx.run_completed else []:
                    _append_ui_action(turn_ctx, card)
                while emitted_ui_actions < len(turn_ctx.ui_actions):
                    ui_event = CustomEvent(type=EventType.CUSTOM, name="bizhub_ui_action", value=turn_ctx.ui_actions[emitted_ui_actions])
                    emitted_ui_actions += 1
                    yield encoder.encode(ui_event)
                while emitted_cards < len(turn_ctx.confirm_cards):
                    card_event = CustomEvent(type=EventType.CUSTOM, name="bizhub_confirm_card", value=turn_ctx.confirm_cards[emitted_cards])
                    emitted_cards += 1
                    yield encoder.encode(card_event)
            yield encoder.encode(event)
            if ev_type == EventType.TOOL_CALL_RESULT:
                while emitted_ui_actions < len(turn_ctx.ui_actions):
                    ui_event = CustomEvent(type=EventType.CUSTOM, name="bizhub_ui_action", value=turn_ctx.ui_actions[emitted_ui_actions])
                    emitted_ui_actions += 1
                    yield encoder.encode(ui_event)
                while emitted_cards < len(turn_ctx.confirm_cards):
                    card_event = CustomEvent(type=EventType.CUSTOM, name="bizhub_confirm_card", value=turn_ctx.confirm_cards[emitted_cards])
                    emitted_cards += 1
                    yield encoder.encode(card_event)


def _run_status_text(run: Any) -> str:
    status = getattr(run, "status", None)
    return str(status.value if hasattr(status, "value") else status or "").strip().upper()


def _run_card_projection(run: Any) -> list[dict[str, Any]]:
    """只认跑完的那一轮：中途停下、出错、暂停的轮次不挂卡（不会出现半截卡）。版本不认识就不挂，正文照常。"""
    if _run_status_text(run) != "COMPLETED":
        return []
    meta = getattr(run, "metadata", None)
    projection = meta.get("bizhub_cards") if isinstance(meta, Mapping) else None
    if not isinstance(projection, Mapping) or projection.get("v") != CARD_PROJECTION_VERSION:
        return []
    return [dict(item) for item in projection.get("items") or [] if isinstance(item, Mapping)]


async def get_supervisor_session(
    *,
    claims: Mapping[str, Any],
    last_n_runs: int | None = None,
    session_db_override: Any = None,
) -> dict[str, Any]:
    """Read the authenticated user's persistent single-window conversation history from SQLite.

    第二期：按轮读顶层运行，正文照旧（用户原话、助手正文），跑完的那一轮把落库的只读卡片投影挂到这一轮最后一条助手消息上；
    只有卡片没有正文的轮次给一条空正文的卡片消息。只给了最近几轮时明确返回 has_more，不静默截断。"""
    from agno.db.base import SessionType

    user_id = resolve_user_id(claims)
    session_id = default_session_id(user_id)
    session_db = session_db_override or open_team_db()
    sess = await session_db.get_session(session_id=session_id, session_type=SessionType.TEAM, user_id=user_id)
    if sess is None:
        return {"session_id": session_id, "user_id": user_id, "messages": [], "run_count": 0,
                "cards_v": CARD_PROJECTION_VERSION, "has_more": False}
    top_runs = [run for run in sess.runs or [] if getattr(run, "parent_run_id", None) is None]
    has_more = last_n_runs is not None and len(top_runs) > last_n_runs
    if last_n_runs is not None:
        top_runs = top_runs[-last_n_runs:] if last_n_runs > 0 else []
    messages: list[dict[str, Any]] = []
    for run in top_runs:
        run_messages: list[dict[str, Any]] = []
        for msg in getattr(run, "messages", None) or []:
            if getattr(msg, "from_history", False):
                continue
            role = str(msg.role)
            if role == "tool" and getattr(msg, "stop_after_tool_call", False):
                # 结论和卡片同轮出的那一轮：正文是出卡工具原样流出的那句结论（框架 show_result），按助手正文显示。
                role = "assistant"
            if role not in {"user", "assistant"}:
                continue
            content = str(msg.content or "")
            if role == "user":
                content = _ADDITIONAL_CONTEXT_BLOCK_RE.sub("", content).strip()
            if not content.strip():
                continue
            run_messages.append({"id": getattr(msg, "id", None), "role": role, "content": content,
                                 "created_at": getattr(msg, "created_at", None)})
        if items := _run_card_projection(run):
            last_assistant = next((item for item in reversed(run_messages) if item["role"] == "assistant"), None)
            if last_assistant is None:
                last_assistant = {"id": f"{getattr(run, 'run_id', '')}:cards", "role": "assistant", "content": "",
                                  "created_at": getattr(run, "created_at", None)}
                run_messages.append(last_assistant)
            last_assistant["ui_actions"] = items
        messages.extend(run_messages)
    return {"session_id": session_id, "user_id": user_id, "messages": messages, "run_count": len(sess.runs or []),
            "cards_v": CARD_PROJECTION_VERSION, "has_more": has_more}


async def reset_supervisor_session(*, claims: Mapping[str, Any], session_db_override: Any = None) -> dict[str, Any]:
    """Clear the authenticated user's persistent single-window session to start fresh."""
    user_id = resolve_user_id(claims)
    session_id = default_session_id(user_id)
    session_db = session_db_override or open_team_db()
    deleted = bool(await session_db.delete_session(session_id=session_id, user_id=user_id))
    return {"status": "reset", "session_id": session_id, "user_id": user_id, "deleted": deleted}


async def start_background_team_run(
    prompt: str,
    *,
    claims: Mapping[str, Any],
    db: Any = None,
    model_config: BotModelConfig | None = None,
    model_override: Any = None,
    session_db_override: Any = None,
    catalog: BotCatalog | None = None,
    site_context: str = "",
    todo_context: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Kick off a detached background Agno Team run persisted into the user's main SQLite session."""
    user_id = resolve_user_id(claims)
    session_id = default_session_id(user_id)
    resolver = None if model_override is not None else (lambda spec: build_routed_bot_model(spec, model_config=model_config))
    session_db = session_db_override or open_team_db()
    views_loader, session_glossary = await _load_turn_session_projection(claims)
    turn_ctx = BotTurnContext(db=db, claims=dict(claims), user_message=str(prompt or "").strip(), views_loader_fn=views_loader)
    team = build_supervisor_team(
        model=model_override,
        model_resolver=resolver,
        turn_ctx=turn_ctx,
        session_db=session_db,
        catalog=catalog,
        site_context=site_context,
        custom_glossary=session_glossary,
        todo_context=todo_context,
    )
    out = await team.arun(str(prompt or "").strip(), session_id=session_id, user_id=user_id, background=True)
    status = getattr(out, "status", None)
    return {
        "run_id": str(getattr(out, "run_id", "") or ""),
        "session_id": session_id,
        "user_id": user_id,
        "status": status.value if hasattr(status, "value") else str(status or "PENDING"),
    }


async def list_supervisor_runs(
    *,
    claims: Mapping[str, Any],
    limit: int = 20,
    session_db_override: Any = None,
) -> dict[str, Any]:
    """List persisted background and completed Team runs for the authenticated user."""
    user_id = resolve_user_id(claims)
    session_id = default_session_id(user_id)
    session_db = session_db_override or open_team_db()
    rows = await session_db.get_runs(user_id=user_id, session_id=session_id, limit=max(1, min(int(limit or 20), 100)))
    runs = []
    for run in rows or []:
        status = getattr(run, "status", None)
        run_input_obj = getattr(run, "input", None)
        input_text = getattr(run_input_obj, "input_content", None) if run_input_obj is not None else None
        runs.append({
            "run_id": str(getattr(run, "run_id", "") or ""),
            "session_id": str(getattr(run, "session_id", session_id) or session_id),
            "status": status.value if hasattr(status, "value") else str(status or ""),
            "input": str(input_text or ""),
            "content": str(getattr(run, "content", "") or ""),
            "created_at": getattr(run, "created_at", None),
        })
    return {"session_id": session_id, "user_id": user_id, "runs": runs, "total": len(runs)}


def _raise_if_agno_run_failed(out: Any) -> None:
    """Agno catches provider errors and stores them on RunOutput.status/content; fail closed."""
    status = getattr(out, "status", None)
    status_text = (status.value if hasattr(status, "value") else str(status or "")).strip().lower()
    if status_text in {"error", "failed", "cancelled"}:
        detail = str(getattr(out, "content", "") or "").strip() or f"模型执行失败（{status_text}）"
        raise RuntimeError(detail)


async def run_supervisor_team_reply(
    prompt: str,
    *,
    db: Any = None,
    claims: Mapping[str, Any] | None = None,
    session_id: str | None = None,
    user_id: str = "wechat-supervisor-bot",
    catalog: BotCatalog | None = None,
    session_db_override: Any = None,
    model_override: Any = None,
) -> str:
    """无状态/企微单轮只读问答入口：直接走 Agno v3 Team 与设备间主备路由，永不静默写账。"""
    from backend.modules.platform.agent_runtime.public import agent_activity

    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        raise ValueError("问题不能为空")
    active_catalog = catalog or load_bot_catalog()
    leader_spec = active_catalog.leader()
    site_text, enterprise_rules = await load_site_readonly_context()
    # 企微与后台转发入口一律强制只读身份，绝不放行真保存点预演写权限。
    readonly_claims: dict[str, Any] = {
        **(dict(claims) if isinstance(claims, Mapping) else {}),
        "read_only": True,
        "permissions": ["alerts.read"],
    }
    resolved_user = resolve_user_id({"sub": user_id})
    resolved_session = str(session_id or "").strip() or f"wechat:{resolved_user}:{uuid.uuid4().hex[:12]}"
    resolver = None if model_override is not None else (lambda spec: build_routed_bot_model(spec))
    session_db = session_db_override or open_team_db()
    views_loader, session_glossary = await _load_turn_session_projection(readonly_claims)
    turn_ctx = BotTurnContext(db=db, claims=readonly_claims, user_message=clean_prompt, views_loader_fn=views_loader)
    team = build_supervisor_team(
        model=model_override,
        model_resolver=resolver,
        turn_ctx=turn_ctx,
        session_db=session_db,
        catalog=active_catalog,
        site_context=site_text,
        enterprise_rules=enterprise_rules,
        custom_glossary=session_glossary,
    )
    summary_text = clean_prompt[:24] + ("…" if len(clean_prompt) > 24 else "")
    async with agent_activity.working(
        leader_spec.id,
        f"企微问答：{summary_text}",
        ("理解问题", "查账汇总", "整理答复"),
    ):
        out = await team.arun(clean_prompt, session_id=resolved_session, user_id=resolved_user)
    _raise_if_agno_run_failed(out)
    return str(getattr(out, "content", "") or "").strip()


async def run_readonly_agno_agent(
    prompt: str,
    *,
    agent_id: str = "director-brief",
    agent_label: str = "控制室总监简报",
    instructions: str = "",
    include_erp_tools: bool = True,
    db: Any = None,
    model_override: Any = None,
) -> dict[str, Any]:
    """后台只读单 Agent（大屏控制室简报、早报筛选等）：绑定设备间主备路由、6 个只读 ERP 工具与用量回写。"""
    from agno.agent import Agent

    clean_prompt = str(prompt or "").strip()
    if not clean_prompt:
        return {"text": "", "model": "", "usage": {}}

    if model_override is not None:
        sdk_model = model_override
        model_name = str(getattr(model_override, "id", "") or "override")
    else:
        primary_cfg, fallback_cfg = resolve_bot_route_configs(agent_id)
        sdk_model = build_routed_agno_model(
            agent_id=agent_id,
            agent_label=agent_label,
            primary_config=primary_cfg,
            fallback_config=fallback_cfg,
            track_activity=True,
        )
        model_name = primary_cfg.model

    site_text, enterprise_rules = ("", ())
    if include_erp_tools:
        site_text, enterprise_rules = await load_site_readonly_context()

    sections = [str(instructions or "").strip()]
    if site_text:
        sections.append("## 当前站点只读数据地图\n" + site_text)
    if enterprise_rules:
        sections.append("## 当前企业只读业务规则与页面口径\n" + "\n\n".join(enterprise_rules))
    full_instructions = "\n\n".join(part for part in sections if part)

    readonly_claims = {"role": "viewer", "read_only": True, "permissions": ["alerts.read"]}
    turn_ctx = BotTurnContext(db=db, claims=readonly_claims, user_message=clean_prompt)
    tools = build_agno_tools((*READONLY_ERP_TOOLS, READONLY_COMPUTE_TOOL), turn_ctx) if include_erp_tools else []
    agent = Agent(
        id=agent_id,
        name=agent_label,
        model=sdk_model,
        instructions=full_instructions or None,
        tools=tools,
        add_datetime_to_context=True,
        timezone_identifier=SUPERVISOR_TIMEZONE,
        datetime_format=SUPERVISOR_DATETIME_FORMAT,
        tool_call_limit=READONLY_AGENT_TOOL_CALL_LIMIT,
        markdown=False,
        telemetry=False,
    )
    out = await agent.arun(clean_prompt)
    _raise_if_agno_run_failed(out)
    metrics = getattr(out, "metrics", None)
    usage: dict[str, Any] = {}
    if metrics is not None:
        usage = {
            "input_tokens": int(getattr(metrics, "input_tokens", 0) or 0),
            "output_tokens": int(getattr(metrics, "output_tokens", 0) or 0),
            "total_tokens": int(getattr(metrics, "total_tokens", 0) or 0),
        }
    return {
        "text": str(getattr(out, "content", "") or "").strip(),
        "model": model_name,
        "usage": usage,
        "tool_calls": list(turn_ctx.tool_calls),
    }
