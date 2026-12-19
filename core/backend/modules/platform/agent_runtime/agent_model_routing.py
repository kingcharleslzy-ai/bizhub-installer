"""智能助手的模型调度：每位助手用哪个主模型、哪个备用模型，以及按天记的用量。

国外模型（GPT、Gemini）走美国模型网关；DeepSeek、Kimi 由正式机直连国内官方兼容接口。
智谱 GLM、火山方舟豆包对话已于 2026-12-06 停用（所有者：项目不用智谱；豆包只用语音识别，语音另走
``volcengine_asr``，不经这里），存过的这两家主备选择按默认处理。
主模型遇到超时、限流、服务端错误或连不上，配了备用就自动换备用重发这一次请求，并记一次备用切换。

两份小文件放在部署目录 ``data/agent-team/``：``model-routes.json`` 只存所有者改过的主备选择和思考等级
（没改过的助手照代码里的默认，删掉改动即恢复默认）；``model-usage.json`` 按（日期、助手、模型）
累计调用、请求、失败、备用切换、输入输出字数和耗时。几个进程（网页、后台读单）同时写，
用同一把文件锁串行读改写，原子替换落盘，权限 600。这里不碰 ERPNext 和老库。

密钥只在本进程里用来发请求，任何读口都不返回密钥字符。
"""

from __future__ import annotations

from contextlib import contextmanager
import hashlib
from dataclasses import dataclass, replace
from datetime import datetime, timedelta
import fcntl
import json
import logging
import os
from pathlib import Path
import tempfile
import time
from typing import Any, Iterator, Mapping
from zoneinfo import ZoneInfo

from backend.config import settings

logger = logging.getLogger(__name__)

ROUTES_FILE = "model-routes.json"
USAGE_FILE = "model-usage.json"
USAGE_KEEP_DAYS = 62
# 用量从这一天起按助手实时累计；之前的调用没有按助手、按模型记过字数。
USAGE_STARTED_ON = "2026-12-04"
# 逐次运行历史只留最近这么多笔（和按天合计同一个文件）：按会话、批次、任务号查哪一次慢、哪一次失败（总蓝图第一期，事项 #419）。
USAGE_RECENT_KEEP = 300


@dataclass(frozen=True)
class ChannelSpec:
    channel_id: str
    label: str
    vendor: str
    region: str  # 海外 / 国内
    route_zh: str
    api: str  # responses / chat_completions
    base_url_field: str = ""
    api_key_field: str = ""


CHANNELS: tuple[ChannelSpec, ...] = (
    ChannelSpec("gemini", "Google Gemini", "Google", "海外", "经美国模型网关，会员授权与赠送密钥池化轮换", "responses"),
    ChannelSpec("us_gateway", "GPT（美国模型网关）", "OpenAI", "海外", "经美国模型网关，会员池优先、官方接口兜底", "responses"),
    ChannelSpec("deepseek", "DeepSeek 深度求索", "深度求索", "国内", "北京正式机直连官方接口", "chat_completions",
                "deepseek_base_url", "deepseek_api_key"),
    ChannelSpec("kimi", "Kimi 月之暗面", "月之暗面", "国内", "北京正式机直连官方接口", "chat_completions",
                "kimi_code_base_url", "kimi_code_api_key"),
)
CHANNEL_BY_ID = {channel.channel_id: channel for channel in CHANNELS}
GATEWAY_CHANNELS = frozenset({"us_gateway", "gemini"})


@dataclass(frozen=True)
class ModelSpec:
    model_id: str
    label: str
    channel_id: str
    tags: tuple[str, ...]
    vision: bool
    tools: bool = True
    # 这个模型实际支持的思考等级（按各厂商官方文档与北京正式机实测核定）；不分档的模型为空。
    efforts: tuple[str, ...] = ("low", "medium", "high", "xhigh")
    # 按量付费：每次调用真花钱（不是会员池）。做备用时受每天花费上限管（见 per_use_fallback_allowed）。
    per_use: bool = False
    # 只控制总管的思考展示。未声明的型号只展示查账进度，工具往返仍保留模型原文。
    chinese_reasoning: bool = False


# 全站思考等级的单一事实源：每档中文名与语义深度顺位（xhigh 与 max 同处“最深”档位，跨厂商切模型平滑对应）。
EFFORT_LABELS_ZH: Mapping[str, str] = {
    "none": "不思考",
    "low": "快",
    "medium": "标准",
    "high": "深",
    "xhigh": "最深",
    "max": "最深",
}
_EFFORT_RANKS: Mapping[str, int] = {
    "none": 0,
    "low": 1,
    "medium": 2,
    "high": 3,
    "xhigh": 4,
    "max": 4,
}
EFFORT_LEVELS: tuple[str, ...] = ("none", "low", "medium", "high", "xhigh", "max")
_GPT_EFFORTS: tuple[str, ...] = ("low", "medium", "high", "xhigh")
_GEMINI_EFFORTS: tuple[str, ...] = ("low", "medium", "high")
# DeepSeek V4 官方四档（已实测 HTTP 200）：none 走 thinking.disabled（零思考），low/high/max 走 thinking.enabled。
_DEEPSEEK_EFFORTS: tuple[str, ...] = ("none", "low", "high", "max")
# Kimi K3 / K3.1 Pro 官方三档（已实测 HTTP 200；k3.1-pro 禁思考会报 HTTP 400，故不开放 none）。
_KIMI_EFFORTS: tuple[str, ...] = ("low", "high", "max")
# 配了 DeepSeek 钥匙时总管的默认主模型：国内直连低延迟＋强工具调用（事项 #135）。
DEFAULT_SUPERVISOR_DEEPSEEK_MODEL = "deepseek-v4-pro"


# 可选模型（另按美国网关实际列出的 GPT、Gemini 对话型号补充）。标签只写能力，不写评价。
MODELS: tuple[ModelSpec, ...] = (
    ModelSpec("gpt-6.3-astra", "GPT-6.3 Astra", "us_gateway", ("深度推理", "多模态认图", "工具调用"), True, efforts=_GPT_EFFORTS),
    ModelSpec("gpt-6.2-sol", "GPT-6.2 Sol", "us_gateway", ("深度推理", "多模态认图", "工具调用"), True, efforts=_GPT_EFFORTS),
    ModelSpec("gpt-6.1-sol", "GPT-6.1 Sol", "us_gateway", ("深度推理", "多模态认图", "工具调用"), True, efforts=_GPT_EFFORTS),
    # 同一型号走美国网关上的 OpenAI 官方按量钥匙（网关别名，只这把钥匙认），所有者 12-07 批试跑：比订阅通道的准确率、用时和花费。
    ModelSpec("gpt-6.2-sol-api", "GPT-6.2 Sol（官方按量）", "us_gateway", ("深度推理", "多模态认图", "工具调用"), True,
              efforts=_GPT_EFFORTS, per_use=True),
    ModelSpec("deepseek-v4-flash", "DeepSeek V4 Flash", "deepseek", ("国内高速", "工具调用"), False,
              efforts=_DEEPSEEK_EFFORTS, chinese_reasoning=True),
    ModelSpec("deepseek-v4-pro", "DeepSeek V4 Pro", "deepseek", ("深度推理", "国内直连", "工具调用"), False,
              efforts=_DEEPSEEK_EFFORTS, chinese_reasoning=True),
    ModelSpec("k3.1-pro", "Kimi K3.1 Pro", "kimi", ("多模态认图", "深度推理", "国内直连"), True,
              efforts=_KIMI_EFFORTS, chinese_reasoning=True),
    ModelSpec("k3", "Kimi K3", "kimi", ("多模态认图", "国内直连"), True,
              efforts=_KIMI_EFFORTS, chinese_reasoning=True),
)
_MODEL_BY_ID = {model.model_id: model for model in MODELS}
# 已停用渠道的型号前缀：所有者以前存过的主备若是这些型号，按没存过处理（回默认），不往别的渠道乱发。
RETIRED_MODEL_PREFIXES: tuple[str, ...] = ("glm", "doubao")
# 所有者 12-07 拍板：「允许用已接通且零失败的官方按量付费钥匙做应急兜底（平时主通道正常不花钱，仅报错那几笔走按量）」。
DEFAULT_EMERGENCY_FALLBACK_MODEL = "gpt-6.2-sol-api"
# 按量兜底每天花费上限，所有者 12-08 原话：“每天 5 美元 是我的原话”（数在 settings.agent_per_use_fallback_daily_cap_usd）。
# 为什么：按量钥匙真花钱，主通道一直坏就会一直走按量，没上限是无底洞。到了上限当天不再转按量（主模型失败就照失败处理），
# 报一件系统问题“按量兜底到了每天上限”交值班台查主通道；第二天花费从零算，自动恢复、自动关。
# 超时的那笔也不转按量：超时多半是这笔本身太大或上游慢，转过去最费钱，剩下的时限也不够跑完。


def is_per_use(model_id: str | None) -> bool:
    return bool(model_id) and model_spec(str(model_id)).per_use


def per_use_spend_usd(day: str | None = None) -> float:
    """这一天（默认今天）按量付费模型的花费估算：输入、输出字数照官方单价折美元；缓存命中不打折，宁可多算。"""

    data = _read_json(store_dir() / USAGE_FILE, {})
    days = data.get("days") if isinstance(data.get("days"), dict) else {}
    agents = days.get(day or business_day())
    if not isinstance(agents, dict):
        return 0.0
    input_tokens = output_tokens = 0
    for models in agents.values():
        if not isinstance(models, dict):
            continue
        for model_id, row in models.items():
            if isinstance(row, dict) and is_per_use(model_id):
                input_tokens += int(row.get("input_tokens") or 0)
                output_tokens += int(row.get("output_tokens") or 0)
    return (input_tokens * float(settings.agent_per_use_input_usd_per_million)
            + output_tokens * float(settings.agent_per_use_output_usd_per_million)) / 1_000_000


def server_per_use_cap_usd() -> float:
    """正式机这边每天能花的按量美元：总上限减去划给本机值班台的份额（值班台在本机自己记账）。"""

    return max(0.0, float(settings.agent_per_use_fallback_daily_cap_usd)
               - float(settings.agent_per_use_duty_desk_share_usd))


def per_use_cap_reached(day: str | None = None) -> tuple[bool, float]:
    """（今天正式机按量花费到没到它那份上限，已花多少美元）。"""

    spent = per_use_spend_usd(day)
    return spent >= server_per_use_cap_usd(), spent


def per_use_fallback_allowed(model_id: str | None, *, timed_out: bool = False) -> bool:
    """这次失败能不能换到这个备用模型：不是按量的照旧能换；按量的要没超时、今天没到上限。"""

    if not is_per_use(model_id):
        return True
    if timed_out:
        return False
    return not per_use_cap_reached()[0]


def is_timeout_failure(exc: BaseException) -> bool:
    """请求超时（含 408、整轮时限用完）。"""

    if isinstance(exc, TimeoutError):
        return True
    try:
        import httpx
        from openai import APIStatusError, APITimeoutError
    except ImportError:  # pragma: no cover - SDK always installed with the agent runtime
        return False
    if isinstance(exc, (httpx.TimeoutException, APITimeoutError)):
        return True
    if (isinstance(exc, APIStatusError) and exc.status_code == 408) or getattr(exc, "status_code", None) == 408:
        return True
    from .sdk_runner import stream_failure_detail

    text = stream_failure_detail(exc).lower()
    return "request_timeout" in text or "deadline_exceeded" in text or "timed out" in text


def is_retired(model_id: str | None) -> bool:
    return str(model_id or "").strip().lower().startswith(RETIRED_MODEL_PREFIXES)


def channel_of(model_id: str) -> str:
    """模型属于哪条渠道：登记过的按登记，没登记的按厂商型号前缀认。"""

    known = _MODEL_BY_ID.get(model_id)
    if known is not None:
        return known.channel_id
    name = str(model_id or "").strip().lower()
    for prefix, channel in (("gemini", "gemini"), ("deepseek", "deepseek"), ("kimi", "kimi"), ("k3", "kimi")):
        if name.startswith(prefix):
            return channel
    return "us_gateway"


def model_spec(model_id: str) -> ModelSpec:
    known = _MODEL_BY_ID.get(model_id)
    if known is not None:
        return known
    channel = channel_of(model_id)
    vision = channel in GATEWAY_CHANNELS or channel == "kimi" or model_id.endswith("v")
    efforts = (
        _GPT_EFFORTS if channel == "us_gateway"
        else _GEMINI_EFFORTS if channel == "gemini"
        else _DEEPSEEK_EFFORTS if channel == "deepseek"
        else _KIMI_EFFORTS if channel == "kimi"
        else ()
    )
    return ModelSpec(model_id, model_id, channel, ("多模态认图", "工具调用") if vision else ("工具调用",), vision,
                     efforts=efforts)


def effort_label_zh(level: str | None) -> str:
    key = str(level or "").strip().lower()
    return EFFORT_LABELS_ZH.get(key, "")


def effort_options_for(model: ModelSpec | str) -> list[dict[str, str]]:
    """返回这个模型实际支持的思考等级与中文名列表，供前端动态渲染，不硬编码灰死按钮。"""

    spec = model if isinstance(model, ModelSpec) else model_spec(model)
    return [{"key": key, "label": EFFORT_LABELS_ZH.get(key, key)} for key in spec.efforts]


def effort_for(model_id: str | None, level: str | None) -> str | None:
    """把选定的思考等级落到具体模型：这个模型没有这一档就取它有的、最近的一档（一样近取高的，和厂商自己的换算一致）。"""

    if not model_id or not level:
        return None
    normalized = str(level).strip().lower()
    supported = model_spec(model_id).efforts
    if not supported:
        return None
    if normalized in supported:
        return normalized
    rank = _EFFORT_RANKS.get(normalized, max(_EFFORT_RANKS.values()))
    return min(supported, key=lambda item: (abs(_EFFORT_RANKS.get(item, 0) - rank), -_EFFORT_RANKS.get(item, 0)))


@dataclass(frozen=True)
class AgentRouteSpec:
    agent_id: str
    name_zh: str
    needs_vision: bool
    needs_tools: bool
    channels: tuple[str, ...]  # 这位助手的调用通道能接的渠道
    switchable: bool = True


_ALL_CHANNELS = tuple(channel.channel_id for channel in CHANNELS)
AGENT_ROUTES: tuple[AgentRouteSpec, ...] = (
    AgentRouteSpec("supervisor", "总管", False, True, _ALL_CHANNELS),
    AgentRouteSpec("duty-desk", "云端值班台", False, True, _ALL_CHANNELS),
    AgentRouteSpec("director", "值班总监问答助手", False, True, _ALL_CHANNELS),
    AgentRouteSpec("director-brief", "控制室总监简报助手", False, False, ("us_gateway", "gemini", "deepseek")),
    *(AgentRouteSpec(reader["agent_id"], reader["name"], True, True, _ALL_CHANNELS)
      for reader in settings.agent_team_readers),
    *(() if any(r.get("agent_id") == "generic_reader" for r in settings.agent_team_readers)
      else (AgentRouteSpec("generic_reader", "通用读单员", True, True, _ALL_CHANNELS),)),
    # 看图复核的发送口只接美国网关和 Kimi 两种。
    AgentRouteSpec("visual-verifier", "视觉复核助手", True, False, ("us_gateway", "gemini", "kimi")),
    # 办公归档在后台主机发起、正式机代发：此前设 switchable=False（只跟主模型走、无后备），12-07 后台主机两次因单槽主通道偶发拥堵
    # 无后备直接整轮崩溃退出；按所有者 12-07 拍板（owner-decisions 第十二节）一并放开主备切换并默认以官方按量通道应急兜底。
    AgentRouteSpec("office-archive", "办公归档识单助手", False, False, ("us_gateway", "gemini")),
    # 员工手动录入的快速预填（事项 #225，方案 FINAL-PLAN 3.2）：单独登记一位助手，用量按助手名分开记，不和读单、总管混；
    # 走统一单轮路由口（call_routed_responses），默认不设备用，不占“每天 5 美元”按量兜底（见 default_route）。
    AgentRouteSpec("entry-prefill", "录入预填助手", False, False, _ALL_CHANNELS),
)
AGENT_ROUTE_BY_ID = {agent.agent_id: agent for agent in AGENT_ROUTES}


def _emergency_gateway_fallback(primary_model: str | None) -> str | None:
    primary = str(primary_model or "").strip()
    if not primary or primary == DEFAULT_EMERGENCY_FALLBACK_MODEL:
        return None
    return DEFAULT_EMERGENCY_FALLBACK_MODEL


def default_route(agent_id: str) -> tuple[str, str | None]:
    """没改过时的主备：主通道优先，未显式配置其他后备的助手默认以官方按量通道应急兜底（所有者 12-07）。"""

    if agent_id in {"director", "supervisor", "duty-desk"}:
        deepseek_ready = bool(str(settings.deepseek_api_key or "").strip())
        gateway_ready = channel_configured("us_gateway")
        fallback_enabled = bool(settings.supervisor_deepseek_fallback_enabled)
        if deepseek_ready:
            # 配了 DeepSeek 钥匙时总管默认主模型走国内直连 DeepSeek V4 Pro（低延迟＋强工具调用，#135）；
            # 备用在网关已配置且允许回退时自动回退美国网关主模型，否则不设备用。
            fallback = settings.agent_model if (fallback_enabled and gateway_ready) else None
            return DEFAULT_SUPERVISOR_DEEPSEEK_MODEL, fallback
        if settings.supervisor_tool_planner_provider == "deepseek":
            return DEFAULT_SUPERVISOR_DEEPSEEK_MODEL, (settings.agent_model if (fallback_enabled and gateway_ready) else None)
        # 未配 DeepSeek 钥匙的通用站点照旧走主配置，确保多客户兼容。
        return settings.agent_model, _emergency_gateway_fallback(settings.agent_model)
    if agent_id == "director-brief":
        # 控制室总监简报是单轮轻量摘要，有 DeepSeek 钥匙时默认优先走国产快模型（deepseek-v4-flash），
        # 避免后台周期刷新消耗美国网关额度（#121）；无 DeepSeek 钥匙时再回退主模型。设备间手动覆盖仍以用户选择为准。
        deepseek_ready = bool(str(settings.deepseek_api_key or "").strip())
        gateway_ready = channel_configured("us_gateway")
        configured_model = str(settings.dashboard_director_brief_model or "").strip()
        if deepseek_ready:
            primary = (
                configured_model
                if (configured_model and channel_of(configured_model) == "deepseek")
                else str(settings.supervisor_deepseek_model or "deepseek-v4-flash").strip()
            )
            fallback = (
                settings.agent_model
                if (settings.supervisor_deepseek_fallback_enabled and gateway_ready)
                else None
            )
            return primary, fallback
        primary = configured_model or settings.agent_model
        return primary, _emergency_gateway_fallback(primary)
    if agent_id == "entry-prefill":
        # 录入预填默认不设备用：主通道不通就让员工手填，不走按量付费兜底（方案 3.2“独立预算”，事项 #225）。
        if channel_configured("us_gateway"):
            return settings.resolved_agent_visual_model, None
        if channel_configured("kimi"):
            kimi_model = str(settings.business_agent_wechat_visual_model or "").strip()
            return (kimi_model if channel_of(kimi_model) == "kimi" else "k3.1-pro"), None
        if channel_configured("deepseek"):
            return DEFAULT_SUPERVISOR_DEEPSEEK_MODEL, None
        return settings.resolved_agent_visual_model, None
    if agent_id == "visual-verifier":
        if settings.business_agent_wechat_visual_provider == "kimi":
            return settings.business_agent_wechat_visual_model, (
                settings.resolved_agent_visual_model if settings.business_agent_wechat_visual_fallback_enabled else None)
        primary = settings.resolved_agent_visual_model
        return primary, _emergency_gateway_fallback(primary)
    primary = settings.agent_model
    if not channel_configured(channel_of(primary)):
        if channel_configured("kimi"):
            kimi_model = str(settings.business_agent_wechat_visual_model or "").strip()
            return (kimi_model if channel_of(kimi_model) == "kimi" else "k3.1-pro"), None
        if channel_configured("deepseek"):
            return DEFAULT_SUPERVISOR_DEEPSEEK_MODEL, None
    fallback = _emergency_gateway_fallback(primary) if channel_configured("us_gateway") else None
    return primary, fallback


def default_effort(agent_id: str) -> str | None:
    """没改过时的思考等级：和改造前各助手实际发给模型的一致。"""

    if agent_id in {"director", "supervisor", "duty-desk"}:
        if bool(str(settings.deepseek_api_key or "").strip()) or settings.supervisor_tool_planner_provider == "deepseek":
            return str(settings.supervisor_deepseek_reasoning_effort or "low").strip().lower() or "low"
        return str(settings.supervisor_agent_reasoning_effort or "high").strip().lower()
    if agent_id == "director-brief":
        return str(settings.dashboard_director_brief_reasoning_effort or "low").strip().lower() or "low"
    if agent_id == "entry-prefill":
        return "low"  # 只抄字面、8 秒内要出结果（方案 3.2），不需要深想
    spec = AGENT_ROUTE_BY_ID.get(agent_id)
    if spec is None or not spec.switchable:
        return None
    return str(settings.business_agent_semantic_reasoning_effort or "").strip().lower() or None


def gateway_chat_channel(model_id: str) -> str | None:
    """路由默认走美国网关，不代表网关的审稿、绘图、语音等专用别名可用作对话模型。"""
    channel = channel_of(model_id)
    if channel == "gemini" or (model_id in _MODEL_BY_ID and channel == "us_gateway"):
        return channel
    name = model_id.lower()
    # 按量别名必须显式登记 per_use，不能绕过备用模型的花费上限。
    if name.startswith("gpt-") and name[4:] and set(name.split("-")).isdisjoint({
        "image", "audio", "tts", "transcribe", "realtime", "embedding", "codex", "review", "instruct", "api",
    }):
        return channel
    return None


def available_models(agent_id: str, gateway_models: tuple[str, ...] = ()) -> list[ModelSpec]:
    """这位助手能选的模型（不看渠道当下通不通，通不通由页面另显示）。"""

    spec = AGENT_ROUTE_BY_ID[agent_id]
    candidates: dict[str, ModelSpec] = {model.model_id: model for model in MODELS}
    for model_id in gateway_models:
        if model_id not in candidates and gateway_chat_channel(model_id):
            candidates[model_id] = model_spec(model_id)
    for model_id in default_route(agent_id):
        if model_id and model_id not in candidates:
            candidates[model_id] = model_spec(model_id)
    return [
        model for model in candidates.values()
        if model.channel_id in spec.channels
        and (model.vision or not spec.needs_vision)
        and (model.tools or not spec.needs_tools)
    ]


def channel_configured(channel_id: str) -> bool:
    if channel_id in GATEWAY_CHANNELS:
        return bool(str(settings.supervisor_cliproxy_base_url or "").strip()
                    and str(settings.supervisor_cliproxy_api_key or "").strip())
    channel = CHANNEL_BY_ID[channel_id]
    return bool(str(getattr(settings, channel.base_url_field, "") or "").strip()
                and str(getattr(settings, channel.api_key_field, "") or "").strip())


@dataclass(frozen=True)
class RouteTarget:
    model: str
    channel_id: str
    base_url: str
    api_key: str
    model_api: str

    @property
    def via_gateway(self) -> bool:
        return self.channel_id in GATEWAY_CHANNELS


def route_target(model_id: str, *, gateway_base_url: str, gateway_api_key: str) -> RouteTarget:
    """一个模型怎么发：网关模型用调用方自己的网关钥匙，国内模型用正式机上该厂商的钥匙。"""

    channel_id = channel_of(model_id)
    if channel_id in GATEWAY_CHANNELS:
        return RouteTarget(model_id, channel_id, str(gateway_base_url or "").strip(), str(gateway_api_key or "").strip(), "responses")
    channel = CHANNEL_BY_ID[channel_id]
    return RouteTarget(model_id, channel_id,
                       str(getattr(settings, channel.base_url_field, "") or "").strip(),
                       str(getattr(settings, channel.api_key_field, "") or "").strip(),
                       channel.api)


# ---------------------------------------------------------------- 两份小文件


def store_dir() -> Path:
    return Path(settings.deploy_path("data", "agent-team"))


@contextmanager
def _locked() -> Iterator[Path]:
    directory = store_dir()
    directory.mkdir(parents=True, exist_ok=True, mode=0o700)
    with open(directory / ".lock", "a+") as handle:
        fcntl.flock(handle, fcntl.LOCK_EX)
        try:
            yield directory
        finally:
            fcntl.flock(handle, fcntl.LOCK_UN)


def _read_json(path: Path, default: dict[str, Any]) -> dict[str, Any]:
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError:
        return default
    except (OSError, ValueError):
        logger.warning("agent team store unreadable: %s", path.name, exc_info=True)
        return default
    return data if isinstance(data, dict) else default


def _write_json(path: Path, data: Mapping[str, Any]) -> None:
    fd, temp = tempfile.mkstemp(dir=str(path.parent), prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            json.dump(data, handle, ensure_ascii=False, sort_keys=True, indent=1)
            handle.flush()
            os.fsync(handle.fileno())
        os.chmod(temp, 0o600)
        os.replace(temp, path)
    except BaseException:
        Path(temp).unlink(missing_ok=True)
        raise


def load_route_overrides() -> dict[str, dict[str, Any]]:
    data = _read_json(store_dir() / ROUTES_FILE, {})
    agents = data.get("agents") if isinstance(data.get("agents"), dict) else {}
    return {key: value for key, value in agents.items() if key in AGENT_ROUTE_BY_ID and isinstance(value, dict)}


def _route_digest(agent_id: str, overrides: Mapping[str, Any]) -> str:
    selected = overrides.get(agent_id)
    if selected is None and agent_id == "supervisor":
        selected = overrides.get("director")
    raw = json.dumps([agent_id, selected], sort_keys=True, ensure_ascii=False)
    return hashlib.sha256(raw.encode()).hexdigest()


def effective_route(agent_id: str) -> dict[str, Any]:
    """生效的主备和思考等级。``customized``：所有者改过任何一项；``models_customized``：主备和默认不同。"""

    primary, fallback = default_route(agent_id)
    effort = effort_for(primary, default_effort(agent_id))
    base = {"default_primary_model": primary, "default_fallback_model": fallback, "default_reasoning_effort": effort}
    overrides = load_route_overrides()
    base["digest"] = _route_digest(agent_id, overrides)
    override = overrides.get(agent_id)
    # 平滑衔接旧“总监”配置：尚未单独改过 supervisor 时，自动继承 model-routes.json 里已存的 director 主备与思考档。
    if override is None and agent_id == "supervisor":
        override = overrides.get("director")
    if override and str(override.get("primary_model") or "").strip() and not is_retired(override.get("primary_model")):
        chosen_primary = str(override["primary_model"])
        chosen_fallback = None if is_retired(override.get("fallback_model")) else (override.get("fallback_model") or None)
        raw_effort = str(override.get("reasoning_effort") or "").strip().lower() or None
        chosen_effort = raw_effort if raw_effort in EFFORT_LEVELS else None
        effective_eff = effort_for(chosen_primary, chosen_effort or effort)
        return _cap_per_use_fallback(
            {**base, "primary_model": chosen_primary, "fallback_model": chosen_fallback,
             "reasoning_effort": effective_eff, "effort_customized": chosen_effort is not None,
             "customized": True, "models_customized": (chosen_primary, chosen_fallback) != (primary, fallback),
             "updated_at": override.get("updated_at"), "updated_by": override.get("updated_by")})
    return _cap_per_use_fallback(
        {**base, "primary_model": primary, "fallback_model": fallback, "reasoning_effort": effort,
         "effort_customized": False, "customized": False, "models_customized": False,
         "updated_at": None, "updated_by": None})


def _cap_per_use_fallback(route: dict[str, Any]) -> dict[str, Any]:
    """按量备用今天到了花费上限：这一轮不带备用（主备选择本身不变，明天自动恢复）。"""

    route["fallback_paused"] = None
    if is_per_use(route["fallback_model"]):
        reached, spent = per_use_cap_reached()
        if reached:
            route["fallback_paused"] = (f"按量兜底今天已花约 {spent:.2f} 美元，到了每天 "
                                        f"{server_per_use_cap_usd():g} 美元上限（另 {float(settings.agent_per_use_duty_desk_share_usd):g} 美元归值班台），明天恢复")
            route["fallback_model"] = None
    return route


class AgentRouteError(ValueError):
    pass


_KEEP = object()


def _editable_routes(directory: Path, agent_id: str, expected_digest: str) -> dict[str, Any]:
    path = directory / ROUTES_FILE
    try:
        agents = json.loads(path.read_bytes())["agents"] if path.exists() else {}
    except (OSError, ValueError, TypeError, KeyError) as exc:
        raise AgentRouteError("无法核实原配置，未保存") from exc
    if not isinstance(agents, dict) or _route_digest(agent_id, agents) != expected_digest:
        raise AgentRouteError("原配置已变化，请刷新后重新确认")
    return agents


def save_route(agent_id: str, *, expected_digest: str, primary_model: str, fallback_model: str | None, actor: str,
               gateway_models: tuple[str, ...] = (), reasoning_effort: Any = _KEEP) -> dict[str, Any]:
    """存主备和思考等级；不带思考等级（旧页面）就保留原来定的那一档。"""

    spec = AGENT_ROUTE_BY_ID.get(agent_id)
    if spec is None:
        raise AgentRouteError("没有这位助手")
    if not spec.switchable:
        raise AgentRouteError("这位助手跟美国网关主模型走，不单独切换")
    allowed = {model.model_id for model in available_models(agent_id, gateway_models)}
    primary = str(primary_model or "").strip()
    fallback = str(fallback_model or "").strip() or None
    if primary not in allowed:
        raise AgentRouteError("这位助手不能用这个主模型")
    if fallback is not None and fallback not in allowed:
        raise AgentRouteError("这位助手不能用这个备用模型")
    if fallback == primary:
        raise AgentRouteError("备用模型要和主模型不同")
    for model_id in (primary, fallback):
        if model_id and not channel_configured(channel_of(model_id)):
            raise AgentRouteError(f"{CHANNEL_BY_ID[channel_of(model_id)].label} 还没配钥匙，不能选")
    if reasoning_effort is not _KEEP:
        reasoning_effort = str(reasoning_effort or "").strip().lower() or None
        if reasoning_effort is not None:
            if reasoning_effort not in EFFORT_LEVELS:
                raise AgentRouteError("没有这一档思考等级")
            if reasoning_effort not in model_spec(primary).efforts:
                raise AgentRouteError(f"{model_spec(primary).label} 没有这一档思考等级")
    with _locked() as directory:
        agents = _editable_routes(directory, agent_id, expected_digest)
        default_primary, default_fallback = default_route(agent_id)
        previous = agents.get(agent_id) if isinstance(agents.get(agent_id), dict) else (
            agents.get("director") if agent_id == "supervisor" and isinstance(agents.get("director"), dict) else {}
        )
        raw_previous = previous.get("reasoning_effort")
        effort = (
            effort_for(primary, raw_previous) if raw_previous else None
        ) if reasoning_effort is _KEEP else reasoning_effort
        if effort == effort_for(primary, default_effort(agent_id)):
            effort = None
        if primary == default_primary and fallback == default_fallback and effort is None:
            agents.pop(agent_id, None)
            if agent_id == "supervisor":
                agents.pop("director", None)
        else:
            agents[agent_id] = {"primary_model": primary, "fallback_model": fallback, "reasoning_effort": effort,
                                "updated_at": datetime.now(ZoneInfo(settings.business_timezone)).isoformat(timespec="seconds"),
                                "updated_by": actor}
        _write_json(directory / ROUTES_FILE, {"version": 1, "agents": agents})
    return effective_route(agent_id)


def reset_route(agent_id: str, *, expected_digest: str) -> dict[str, Any]:
    if agent_id not in AGENT_ROUTE_BY_ID:
        raise AgentRouteError("没有这位助手")
    with _locked() as directory:
        agents = _editable_routes(directory, agent_id, expected_digest)
        agents.pop(agent_id, None)
        if agent_id == "supervisor":
            agents.pop("director", None)
        _write_json(directory / ROUTES_FILE, {"version": 1, "agents": agents})
    return effective_route(agent_id)


def business_day(at: datetime | None = None) -> str:
    return (at or datetime.now(ZoneInfo(settings.business_timezone))).astimezone(
        ZoneInfo(settings.business_timezone)).date().isoformat()


def record_usage(agent_id: str, model: str, *, run: bool, ok: bool, fallback: bool,
                 input_tokens: int = 0, output_tokens: int = 0, elapsed_ms: int = 0, ref: str = "") -> None:
    """记一次模型请求；记不进去只写一行日志，不影响业务调用。

    按天合计之外，逐次留一笔（时刻、助手、模型、``ref`` 关联号、成败、耗时、用字）：``ref`` 是这次请求属于哪个
    会话、读单批次或任务（调用口本来就带着的请求号），页面按它把同一件事的几次请求串起来。"""

    try:
        day = business_day()
        now = datetime.now(ZoneInfo(settings.business_timezone)).isoformat(timespec="seconds")
        with _locked() as directory:
            data = _read_json(directory / USAGE_FILE, {})
            days = data.get("days") if isinstance(data.get("days"), dict) else {}
            row = days.setdefault(day, {}).setdefault(agent_id or "other", {}).setdefault(model or "unknown", {})
            row["runs"] = int(row.get("runs") or 0) + (1 if run else 0)
            row["requests"] = int(row.get("requests") or 0) + 1
            row["failed"] = int(row.get("failed") or 0) + (0 if ok else 1)
            row["fallback"] = int(row.get("fallback") or 0) + (1 if fallback else 0)
            row["input_tokens"] = int(row.get("input_tokens") or 0) + max(0, int(input_tokens or 0))
            row["output_tokens"] = int(row.get("output_tokens") or 0) + max(0, int(output_tokens or 0))
            row["elapsed_ms"] = int(row.get("elapsed_ms") or 0) + max(0, int(elapsed_ms or 0))
            row["last_at"] = now
            cutoff = (datetime.fromisoformat(day) - timedelta(days=USAGE_KEEP_DAYS)).date().isoformat()
            days = {key: value for key, value in days.items() if key >= cutoff}
            recent = [item for item in data.get("recent") or () if isinstance(item, dict)]
            recent.append({"at": now, "agent_id": agent_id or "other", "model": model or "unknown",
                           "ref": str(ref or "")[:120], "ok": bool(ok), "fallback": bool(fallback),
                           "elapsed_ms": max(0, int(elapsed_ms or 0)), "input_tokens": max(0, int(input_tokens or 0)),
                           "output_tokens": max(0, int(output_tokens or 0))})
            _write_json(directory / USAGE_FILE, {"version": 1, "started_on": USAGE_STARTED_ON, "days": days,
                                                 "recent": recent[-USAGE_RECENT_KEEP:]})
    except Exception:  # noqa: BLE001
        logger.warning("agent model usage not recorded agent=%s model=%s", agent_id, model, exc_info=True)


def usage_recent() -> list[dict[str, Any]]:
    """最近逐次记下的请求，新的在前。"""
    data = _read_json(store_dir() / USAGE_FILE, {})
    return [item for item in reversed(data.get("recent") or ()) if isinstance(item, dict)]


def per_use_cost_usd(model_id: str | None, input_tokens: int, output_tokens: int) -> float | None:
    """按量付费模型这一笔照官方单价估的美元；订阅或不知道单价的返回 None（页面写“未知”，不拿订阅用量冒充金额）。"""
    if not is_per_use(model_id):
        return None
    return (int(input_tokens or 0) * float(settings.agent_per_use_input_usd_per_million)
            + int(output_tokens or 0) * float(settings.agent_per_use_output_usd_per_million)) / 1_000_000


def usage_days(days: int = 7) -> dict[str, dict[str, dict[str, dict[str, Any]]]]:
    data = _read_json(store_dir() / USAGE_FILE, {})
    stored = data.get("days") if isinstance(data.get("days"), dict) else {}
    today = datetime.fromisoformat(business_day())
    wanted = {(today - timedelta(days=offset)).date().isoformat() for offset in range(max(1, days))}
    return {day: value for day, value in stored.items() if day in wanted and isinstance(value, dict)}


_DIRECT_AGENT_IDS = frozenset(agent.agent_id for agent in AGENT_ROUTES)


def usage_agent_for(metadata: Mapping[str, Any] | None) -> str:
    """直接调网关或 Kimi 的请求记在哪位助手名下（按请求自带的助手标记）。"""

    meta = metadata or {}
    role = str(meta.get("agent_role") or "")
    agent = str(meta.get("agent_id") or "")
    # 定制层助手用自己的名字发请求，按调度登记的哪位助手走主备由调用方写进 route_agent_id。
    routed = str(meta.get("route_agent_id") or "")
    if routed in _DIRECT_AGENT_IDS:
        return routed
    if "visual_verifier" in role:
        return "visual-verifier"
    if agent == "director-brief":
        return "director-brief"
    if agent == "supervisor-agent" or role in {"dashboard_director", "readonly_supervisor"}:
        return "director"
    return agent if agent in _DIRECT_AGENT_IDS else "other"


def record_direct_call(metadata: Mapping[str, Any] | None, model: str, *, attempt: int, ok: bool,
                       usage: Mapping[str, Any] | None, elapsed_seconds: float) -> None:
    try:
        _record_direct_call(metadata, model, attempt=attempt, ok=ok, usage=usage, elapsed_seconds=elapsed_seconds)
    except Exception:  # noqa: BLE001
        logger.warning("agent model usage not recorded model=%s", model, exc_info=True)


def _record_direct_call(metadata: Mapping[str, Any] | None, model: str, *, attempt: int, ok: bool,
                        usage: Mapping[str, Any] | None, elapsed_seconds: float) -> None:
    agent_id = usage_agent_for(metadata)
    usage = usage or {}
    primary = effective_route(agent_id)["primary_model"] if agent_id in AGENT_ROUTE_BY_ID else model

    def count(*keys: str) -> int:
        for key in keys:
            try:
                value = int(usage.get(key) or 0)
            except (TypeError, ValueError):
                value = 0
            if value:
                return value
        return 0

    record_usage(agent_id, model, run=attempt <= 1, ok=ok, fallback=bool(primary and model != primary),
                 input_tokens=count("input_tokens", "prompt_tokens"),
                 output_tokens=count("output_tokens", "completion_tokens"),
                 elapsed_ms=int(max(0.0, elapsed_seconds) * 1000),
                 ref=str((metadata or {}).get("request_id") or ""))


# ---------------------------------------------------------------- 官方 SDK 调用的主备


def _retryable_model_failure(exc: BaseException) -> bool:
    """超时、限流、服务端错误、连不上、账号暂不可用（401/403）：可以换备用模型重发。

    401/403 也换（所有者 12-08：“如果卡随时可以切备用 key”，点名 401 算卡住）：网关唯一的包月账号登录失效或冷却时
    回 401/403，换按量钥匙正好救急；要是网关钥匙本身错了，备用走同一个网关也是 401，不花钱。直连和看图早就这样认。
    """

    try:
        import httpx
        from openai import APIConnectionError, APIError, APIStatusError
    except ImportError:  # pragma: no cover - SDK always installed with the agent runtime
        return False
    from .sdk_runner import ModelBehaviorError, transient_stream_failure

    if isinstance(exc, APIStatusError):
        return exc.status_code in {401, 403, 408, 429} or exc.status_code >= 500
    if isinstance(exc, (APIConnectionError, httpx.TransportError)):
        return True
    return isinstance(exc, (APIError, ModelBehaviorError)) and transient_stream_failure(exc)


def _usage_counts(usage: Any) -> tuple[int, int]:
    from .sdk_runner import sdk_usage_payload

    counts = sdk_usage_payload(usage)
    return counts["input_tokens"], counts["output_tokens"]


class _ClientGroup:
    """主模型和（用到时才建的）备用模型的连接，跑完一并关掉。"""

    def __init__(self, primary: Any) -> None:
        self.clients = [primary] if primary is not None else []

    def add(self, client: Any) -> None:
        if client is not None:
            self.clients.append(client)

    async def close(self) -> None:
        from .sdk_runner import close_sdk_client

        for client in self.clients:
            await close_sdk_client(client)


def _chat_image_inputs(items: Any) -> Any:
    """Chat 工具消息只收文字，原图作为紧随同组工具结果的用户图片交给模型。"""
    if not isinstance(items, list):
        return items
    converted: list[Any] = []
    images: list[dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and item.get("type") == "function_call_output":
            output = item.get("output")
            if isinstance(output, list):
                pictures = [part for part in output if part.get("type") == "input_image"]
                if pictures:
                    images.extend(pictures)
                    text = [part for part in output if part.get("type") == "input_text"]
                    item = {**item, "output": text or "查到的原图附在本组工具结果之后。"}
        elif images:
            converted.append({"role": "user", "content": images})
            images = []
        converted.append(item)
    if images:
        converted.append({"role": "user", "content": images})
    return converted


class RoutedAgentsModel:
    """一次请求先发主模型；可重试的失败且配了备用，就用备用模型重发这一次。每次请求记一笔用量。"""

    def __init__(self, *, primary: Any, primary_name: str, primary_api: str, agent_id: str, fallback_factory: Any,
                 fallback_name: str | None, as_fallback_run: bool, ref: str = "") -> None:
        self._ref = ref
        self._primary_api = primary_api
        self._primary = primary
        self._primary_name = primary_name
        self._agent_id = agent_id
        self._fallback_factory = fallback_factory
        self._fallback_name = fallback_name
        self._fallback_binding: Any = None
        self._as_fallback_run = as_fallback_run
        self.last_success_model = primary_name
        self._run_recorded = False

    @property
    def started_model_call_count(self) -> int:
        count = int(getattr(self._primary, "started_model_call_count", 0) or 0)
        if self._fallback_binding is not None:
            count += int(getattr(self._fallback_binding.model, "started_model_call_count", 0) or 0)
        return count

    def _record(self, model: str, *, ok: bool, fallback: bool, usage: Any, started: float) -> None:
        if ok:
            self.last_success_model = model
        input_tokens, output_tokens = _usage_counts(usage)
        first = not self._run_recorded
        self._run_recorded = True
        record_usage(self._agent_id, model, run=first, ok=ok,
                     fallback=fallback or self._as_fallback_run,
                     input_tokens=input_tokens, output_tokens=output_tokens,
                     elapsed_ms=int((time.monotonic() - started) * 1000), ref=self._ref)

    async def _fallback(self) -> Any:
        if self._fallback_binding is None:
            self._fallback_binding = await self._fallback_factory()
        return self._fallback_binding

    def _can_fall_back(self, exc: BaseException) -> bool:
        return (self._fallback_factory is not None and _retryable_model_failure(exc)
                and per_use_fallback_allowed(self._fallback_name, timed_out=is_timeout_failure(exc)))

    async def get_response(self, *, input: Any, model_settings: dict[str, Any],
                           parallel_tool_calls: bool, **kwargs: Any) -> Any:
        # Stream fragments stay inside one admitted attempt. No tool can have
        # executed when a partial stream fails, so retry the same filtered input.
        async def attempt(model: Any, name: str, api: str, options: dict[str, Any], fallback: bool) -> Any:
            started = time.monotonic()
            try:
                response = await model.get_response(
                    input=_chat_image_inputs(input) if api == "chat_completions" else input,
                    model_settings=options, parallel_tool_calls=parallel_tool_calls and not fallback, **kwargs,
                )
            except Exception as exc:
                self._record(name, ok=False, fallback=fallback, usage=getattr(exc, "usage", None), started=started)
                raise
            self._record(name, ok=True, fallback=fallback, usage=response.usage, started=started)
            return response

        try:
            return await attempt(self._primary, self._primary_name, self._primary_api, model_settings, False)
        except Exception as exc:
            if not self._can_fall_back(exc):
                raise
            logger.warning("agent model fallback agent=%s primary=%s fallback=%s reason=%s",
                           self._agent_id, self._primary_name, self._fallback_name, type(exc).__name__)
        binding = await self._fallback()
        return await attempt(binding.model, binding.model_name, binding.model_api, binding.model_settings, True)


def _sdk_effort_params(
    model_id: str,
    model_api: str,
    effort: str | None,
    extra_body: dict[str, Any] | None,
) -> tuple[str | None, dict[str, Any] | None]:
    """把模型合法思考等级落到 OpenAI SDK 的 reasoning_effort 与 extra_body。

    OpenAI SDK 的 Reasoning.effort 枚举不含 ``max``，直接构造会触发 Pydantic 校验失败；
    DeepSeek ``none`` 需通过 ``thinking.disabled`` 关闭思考链，确保 200 且零思考。
    """

    mapped = effort_for(model_id, effort) if effort else None
    if not mapped:
        return None, extra_body
    merged = dict(extra_body) if isinstance(extra_body, dict) else {}
    if model_api == "chat_completions" and channel_of(model_id) == "deepseek":
        if mapped == "none":
            merged.setdefault("thinking", {"type": "disabled"})
            return None, merged
        merged.setdefault("thinking", {"type": "enabled"})
        if mapped == "max":
            merged["reasoning_effort"] = "max"
            return None, merged
        return mapped, merged
    if model_api == "chat_completions" and mapped == "max":
        merged["reasoning_effort"] = "max"
        return None, merged
    return mapped, (merged or extra_body)


async def routed_sdk_model_binding(*, agent_id: str, model_config: Any, deadline_seconds: float, request_owner: str,
                                   injected_model: Any = None, model_api: str = "responses",
                                   extra_body: dict[str, Any] | None = None, require_tool_completion: bool = False,
                                   error_prefix: str = "business_agents_sdk", apply_route: bool = True,
                                   as_fallback_run: bool = False, selected_route: dict[str, Any] | None = None,
                                   session_key: str = "", fallback_target: RouteTarget | None = None) -> Any:
    """按这位助手的主备选择建官方 SDK 的模型。

    ``apply_route``：主模型和备用由这里按调度文件定（读单）；调用方自己已按调度选好主模型、
    整轮兜底也自己做时（总监）传 False，这里只记用量。``as_fallback_run``：这一整轮本身是备用。
    ``fallback_target``：调用方自己定了主模型、但每次请求卡住也要切的备用（总监：查到一半卡住也切，所有者 12-08）。
    """

    from .heavy_agent_admission_service import production_sdk_model_binding
    from .sdk_runner import SdkModelBinding

    if injected_model is not None:
        return await production_sdk_model_binding(
            model_config=model_config, deadline_seconds=deadline_seconds, request_owner=request_owner,
            injected_model=injected_model, model_api=model_api, extra_body=extra_body, session_key=session_key,
            require_tool_completion=require_tool_completion, error_prefix=error_prefix)
    deadline = time.monotonic() + float(deadline_seconds)
    primary_config, primary_api, primary_extra = model_config, model_api, extra_body
    if apply_route and agent_id in AGENT_ROUTE_BY_ID:
        route = selected_route or effective_route(agent_id)
        gateway = (model_config.base_url, model_config.api_key)
        primary_target = route_target(route["primary_model"], gateway_base_url=gateway[0], gateway_api_key=gateway[1])
        if (route.get("models_customized", route["customized"])
                or not primary_target.via_gateway
                or not (str(getattr(model_config, "base_url", "") or "").strip()
                        and str(getattr(model_config, "api_key", "") or "").strip())):
            primary_config = replace(model_config, base_url=primary_target.base_url, api_key=primary_target.api_key,
                                     primary_model=primary_target.model)
            primary_api = primary_target.model_api
            primary_extra = extra_body if primary_target.model_api == model_api else None
        if route["fallback_model"] and fallback_target is None:
            fallback_target = route_target(route["fallback_model"], gateway_base_url=gateway[0], gateway_api_key=gateway[1])
    # 所有者定了思考等级：主模型和备用各按自己有的档位发。
    chosen_effort: str | None = None
    if apply_route and agent_id in AGENT_ROUTE_BY_ID and hasattr(model_config, "reasoning_effort"):
        effort_route = effective_route(agent_id)
        if effort_route["effort_customized"]:
            chosen_effort = effort_route["reasoning_effort"]
            sdk_effort, primary_extra = _sdk_effort_params(
                primary_config.primary_model, primary_api, chosen_effort, primary_extra
            )
            primary_config = replace(primary_config, reasoning_effort=sdk_effort)
    primary = await production_sdk_model_binding(
        model_config=primary_config, deadline_seconds=deadline_seconds, request_owner=request_owner,
        model_api=primary_api, extra_body=primary_extra, session_key=session_key if primary_extra else "",
        require_tool_completion=require_tool_completion and primary_api == "responses", error_prefix=error_prefix)
    clients = _ClientGroup(primary.owned_client)
    fallback_factory = None
    if fallback_target is not None and fallback_target.base_url and fallback_target.api_key:
        target = fallback_target

        async def build_fallback() -> Any:
            fallback_config = replace(model_config, base_url=target.base_url, api_key=target.api_key, primary_model=target.model)
            fallback_extra: dict[str, Any] | None = None
            if chosen_effort:
                sdk_effort, fallback_extra = _sdk_effort_params(
                    target.model, target.model_api, chosen_effort, None
                )
                fallback_config = replace(fallback_config, reasoning_effort=sdk_effort)
            binding = await production_sdk_model_binding(
                model_config=fallback_config,
                deadline_seconds=max(1.0, deadline - time.monotonic()), request_owner=f"{request_owner}:fallback",
                model_api=target.model_api, extra_body=fallback_extra,
                require_tool_completion=require_tool_completion and target.model_api == "responses",
                error_prefix=error_prefix)
            clients.add(binding.owned_client)
            return binding

        fallback_factory = build_fallback
    model = RoutedAgentsModel(primary=primary.model, primary_name=primary.model_name, primary_api=primary_api, agent_id=agent_id,
                                  fallback_factory=fallback_factory,
                                  fallback_name=fallback_target.model if fallback_target else None,
                                  as_fallback_run=as_fallback_run, ref=request_owner)
    return SdkModelBinding(model, clients, primary.model_name, primary.model_settings,
                           model_api=primary.model_api)


def routed_visual_model_config(model_config: Any, *, agent_id: str = "visual-verifier") -> Any:
    """看图复核按调度换主备（只认美国网关和 Kimi 两种发送口）；默认后备亦一并注入。"""

    route = effective_route(agent_id)
    if route["effort_customized"] and hasattr(model_config, "reasoning_effort"):
        model_config = replace(model_config, reasoning_effort=effort_for(
            route["primary_model"] if route["models_customized"] else getattr(model_config, "model", None),
            route["reasoning_effort"]) or model_config.reasoning_effort)
    if not route["models_customized"] and not route["fallback_model"]:
        return model_config
    if str(getattr(model_config, "provider", "cliproxy")) == "cliproxy":
        gateway = (model_config.base_url, model_config.api_key)
    else:
        gateway = (settings.supervisor_cliproxy_base_url, settings.supervisor_cliproxy_api_key)

    def provider_fields(model_id: str | None) -> tuple[str | None, str | None, str | None, str | None]:
        if not model_id:
            return None, None, None, None
        target = route_target(model_id, gateway_base_url=gateway[0], gateway_api_key=gateway[1])
        provider = "cliproxy" if target.via_gateway else "kimi" if target.channel_id == "kimi" else None
        if provider is None:
            raise AgentRouteError("看图复核只能用美国网关或 Kimi 的模型")
        return provider, target.base_url, target.api_key, target.model

    fallback_provider, fallback_base_url, fallback_api_key, fallback_model = provider_fields(route["fallback_model"])
    if not route["models_customized"]:
        if getattr(model_config, "fallback_model", None):
            return model_config
        return replace(
            model_config,
            fallback_provider=fallback_provider,
            fallback_base_url=fallback_base_url,
            fallback_api_key=fallback_api_key,
            fallback_model=fallback_model,
        )
    provider, base_url, api_key, model = provider_fields(route["primary_model"])
    return replace(model_config, provider=provider, base_url=base_url, api_key=api_key, model=model,
                   region_tools_enabled=provider == "cliproxy" and bool(getattr(model_config, "region_tools_enabled", True)),
                   fallback_provider=fallback_provider, fallback_base_url=fallback_base_url,
                   fallback_api_key=fallback_api_key, fallback_model=fallback_model)


def call_routed_cliproxy_responses(
    agent_id: str,
    *,
    base_url: str,
    api_key: str,
    model: str | None = None,
    reasoning_effort: str | None = None,
    metadata: dict[str, Any] | None = None,
    **kwargs: Any,
) -> Any:
    """直连网关 Responses 的助手（办公归档、控制室总监简报等）共用主备自动切换：平时只走主模型，遇可重试故障自动切备用。"""
    import httpx
    from .cliproxy_agent_client import CliproxyAgentError, call_cliproxy_responses

    route = effective_route(agent_id) if agent_id in AGENT_ROUTE_BY_ID else None
    if route is not None:
        primary_model = str(route["primary_model"] if (route["models_customized"] or not model) else model).strip()
        fallback_model = str(route["fallback_model"] or "").strip() or None
        if route["effort_customized"] and route["reasoning_effort"]:
            reasoning_effort = effort_for(primary_model, route["reasoning_effort"]) or reasoning_effort
    else:
        # 没登记的助手不带备用：主备只给调度里登记过的助手配，免得没人看得到的调用悄悄走按量。
        primary_model = str(model or settings.agent_model).strip()
        fallback_model = None
    primary_target = route_target(primary_model, gateway_base_url=base_url, gateway_api_key=api_key)
    if not primary_target.via_gateway and model:
        # 这条口只会发网关的 Responses；页面上给这位助手选了国内模型（读单走 SDK 能用）时，这里照旧用调用方的型号。
        primary_model = str(model).strip()
        primary_target = route_target(primary_model, gateway_base_url=base_url, gateway_api_key=api_key)
    if fallback_model == primary_model:
        fallback_model = None
    resolved_meta = {"agent_id": agent_id, **(metadata or {}), "route_agent_id": agent_id}
    # 流式出字的：主模型已经吐出字再卡住就不切，免得页面上同一段话出两遍。
    emitted = False
    emit_delta = kwargs.get("emit_delta")
    if callable(emit_delta):
        def tracked_emit_delta(delta: str) -> None:
            nonlocal emitted
            emitted = emitted or bool(delta)
            emit_delta(delta)

        kwargs["emit_delta"] = tracked_emit_delta
    try:
        return call_cliproxy_responses(
            base_url=primary_target.base_url or base_url,
            api_key=primary_target.api_key or api_key,
            model=primary_target.model,
            reasoning_effort=effort_for(primary_target.model, reasoning_effort) if reasoning_effort else None,
            metadata=resolved_meta,
            **kwargs,
        )
    except (CliproxyAgentError, httpx.TransportError, TimeoutError) as exc:
        retryable = not isinstance(exc, CliproxyAgentError) or bool(
            exc.retryable
            or exc.category in {"model_transport", "model_overloaded", "model_rate_limited", "model_auth_unavailable",
                                "model_auth_error", "model_quota_exhausted"}
            or exc.status_code in {401, 403, 408, 429, 500, 502, 503, 504}
        )
        if emitted or not retryable or not fallback_model or not per_use_fallback_allowed(
                fallback_model, timed_out=is_timeout_failure(exc)):
            raise
        fallback_target = route_target(fallback_model, gateway_base_url=base_url, gateway_api_key=api_key)
        if not fallback_target.via_gateway or not (fallback_target.base_url and fallback_target.api_key):
            raise
        logger.warning(
            "direct responses fallback agent=%s primary=%s fallback=%s reason=%s",
            agent_id,
            primary_target.model,
            fallback_target.model,
            exc,
        )
        return call_cliproxy_responses(
            base_url=fallback_target.base_url,
            api_key=fallback_target.api_key,
            model=fallback_target.model,
            reasoning_effort=effort_for(fallback_target.model, reasoning_effort) if reasoning_effort else None,
            metadata=resolved_meta,
            **kwargs,
        )


def _call_chat_completions_single_turn(
    target: RouteTarget, *, prompt: str = "", instructions: str | None = None,
    image_paths: list[Path] | None = None, reasoning_effort: str | None = None,
    text_format: dict[str, Any] | None = None, timeout_seconds: float = 60,
    metadata: dict[str, Any] | None = None, purpose: str | None = None,
    transport_max_attempts: int = 1, **kwargs: Any,
) -> Any:
    import httpx
    from .cliproxy_agent_client import CliproxyAgentError, CliproxyAgentResponse, UNTRUSTED_INPUT_PREAMBLE
    from .kimi_agent_client import call_kimi_chat_completions

    if target.channel_id == "kimi":
        return call_kimi_chat_completions(
            base_url=target.base_url, api_key=target.api_key, model=target.model, prompt=prompt,
            instructions=instructions, image_paths=image_paths, reasoning_effort=reasoning_effort,
            text_format=text_format, timeout_seconds=timeout_seconds, metadata=metadata, purpose=purpose,
            transport_max_attempts=transport_max_attempts, **kwargs,
        )
    if image_paths:
        raise CliproxyAgentError("model_vision_not_supported", category="runtime_configuration", retryable=False)
    messages: list[dict[str, Any]] = []
    if instructions and instructions.strip():
        messages.append({"role": "system", "content": instructions.strip()})
        user_text = f"{UNTRUSTED_INPUT_PREAMBLE}\n\n--- BEGIN UNTRUSTED BUSINESS INPUT ---\n{prompt}"
    else:
        user_text = str(prompt or "")
    messages.append({"role": "user", "content": user_text})
    sdk_effort, extra = _sdk_effort_params(target.model, "chat_completions", reasoning_effort, None)
    body: dict[str, Any] = {"model": target.model, "messages": messages, "stream": False, **(extra or {})}
    if sdk_effort:
        body["reasoning_effort"] = sdk_effort
    if isinstance(text_format, dict):
        body["response_format"] = {"type": "json_object"}
    started = time.monotonic()
    try:
        with httpx.Client(timeout=float(timeout_seconds), trust_env=False) as client:
            resp = client.post(f"{target.base_url.rstrip('/')}/chat/completions",
                               headers={"Authorization": f"Bearer {target.api_key}"}, json=body)
        if resp.status_code >= 400:
            record_direct_call(metadata, target.model, attempt=1, ok=False, usage=None, elapsed_seconds=time.monotonic() - started)
            raise CliproxyAgentError(resp.text[:300], category="model_response_error", status_code=resp.status_code)
        payload = resp.json()
        usage = payload.get("usage") if isinstance(payload, dict) else {}
        choice = ((payload.get("choices") or [{}])[0].get("message") or {}) if isinstance(payload, dict) else {}
        record_direct_call(metadata, target.model, attempt=1, ok=True, usage=usage if isinstance(usage, dict) else None,
                           elapsed_seconds=time.monotonic() - started)
        return CliproxyAgentResponse(text=str(choice.get("content") or "").strip(),
                                     usage=dict(usage) if isinstance(usage, dict) else {},
                                     raw_response=payload if isinstance(payload, dict) else {})
    except CliproxyAgentError:
        raise
    except Exception as exc:
        record_direct_call(metadata, target.model, attempt=1, ok=False, usage=None, elapsed_seconds=time.monotonic() - started)
        raise CliproxyAgentError(str(exc), category="model_transport", retryable=True) from exc


def call_routed_responses(
    agent_id: str, *, base_url: str = "", api_key: str = "", model: str | None = None,
    reasoning_effort: str | None = None, metadata: dict[str, Any] | None = None, **kwargs: Any,
) -> Any:
    """单轮结构化/文本调用统一路由入口：自动适配网关 Responses 与国内 Kimi/DeepSeek Chat Completions。"""
    gw_url, gw_key = base_url or settings.supervisor_cliproxy_base_url, api_key or settings.supervisor_cliproxy_api_key
    route = effective_route(agent_id) if agent_id in AGENT_ROUTE_BY_ID else None
    chosen = str((route["primary_model"] if route and (route["models_customized"] or not model) else model) or settings.agent_model).strip()
    eff = (effort_for(chosen, route["reasoning_effort"]) if route and route["effort_customized"] and route["reasoning_effort"] else reasoning_effort)
    target = route_target(chosen, gateway_base_url=gw_url, gateway_api_key=gw_key)
    if target.via_gateway:
        return call_routed_cliproxy_responses(agent_id, base_url=gw_url, api_key=gw_key, model=model,
                                              reasoning_effort=eff, metadata=metadata, **kwargs)
    return _call_chat_completions_single_turn(
        target, reasoning_effort=effort_for(target.model, eff) if eff else None,
        metadata={"agent_id": agent_id, **(metadata or {}), "route_agent_id": agent_id}, **kwargs,
    )
