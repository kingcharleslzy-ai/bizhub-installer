"""智能助手页：在岗助手的真实档案、主备模型、模型渠道通不通、按天用量。

全部取自线上正在用的东西：读单助手的规矩和步骤、总监的规划提示词与只读工具、
人工纠错沉淀在 ERPNext 评论里的经验、按天累计的模型用量。不编助手、不造数。
改主备模型只经 ``agent_model_routing``（一份受保护的小文件），不碰 ERPNext 单据。
"""

from __future__ import annotations

import ast
import asyncio
from datetime import datetime
import json
import logging
from pathlib import Path
import re
import time
import types
from typing import Any
from zoneinfo import ZoneInfo

import httpx

from backend.config import settings
from backend.modules.platform.agent_runtime.public import agent_model_routing as routing
from backend.modules.platform.operations import volc_asr_client

logger = logging.getLogger(__name__)

CHANNEL_CACHE_SECONDS = 300
MEMORY_CACHE_SECONDS = 300
PROBE_TIMEOUT_SECONDS = 8.0
RECENT_SECONDS = 120

# 后台流水线岗位（自动读单 / 复核 / 归档 / 简报）：读单助手由企业配置 ``agent_team_readers`` 提供。
_BACKGROUND_PROFILES: tuple[dict[str, Any], ...] = (
    {"agent_id": "director-brief", "tier": "background_pipeline", "kind": "brief",
     "duty": "大屏控制室的总监简报，按当前关注事项先查正式账再写一段摘要和逐条建议。",
     "trigger": (f"大屏打开时自动刷新，有变动约 {max(1, settings.dashboard_director_brief_refresh_interval_seconds // 60)} 分钟、"
                 f"平时约 {max(1, settings.dashboard_director_brief_interval_seconds // 60)} 分钟一次"),
     "room": "简报室", "figure": "director"},
    *({**reader, "tier": "background_pipeline"} for reader in settings.agent_team_readers),
    {"agent_id": "visual-verifier", "tier": "background_pipeline", "kind": "visual",
     "duty": "值班台核对有疑问的字段时，只看原图逐字再独立读一遍，不看主读结果。", "trigger": "值班台复核原图",
     "room": "复核室", "figure": "lens"},
    {"agent_id": "office-archive", "tier": "background_pipeline", "kind": "office",
     "duty": "把员工电脑同步来的办公文件分成对账单、凭证附件、批次照片或一般参考，挂到对应单据上。",
     "trigger": "每天 11:30、17:00 办公文件同步", "room": "档案室", "figure": "folder"},
)

# 助手卡上给人看的工具说法。工具自带的说明是写给模型看的（带 part_ref、result_ref 这类栏名），
# 所有者 12-06 定“页面不放给 AI 看的说明”，所以卡上只用这里的人话；没登记的取说明第一句。
_TOOLS_ZH = {
    "search_doctypes": "按名称找 ERPNext 里有哪些单据类型",
    "get_doctype_schema": "看一种单据有哪些栏目",
    "list_documents": "按条件列出正式单据",
    "get_document": "打开一张正式单据看全文",
    "count_documents": "数一类单据有几张",
    "view_source": "看本批来源的原图或原文",
    "erp_search_doctypes": "按名称找 ERPNext 里有哪些单据类型",
    "erp_get_doctype_schema": "看一种单据有哪些栏目",
    "erp_list_documents": "按条件列出正式单据",
    "erp_get_document": "打开一张正式单据看全文",
    "erp_count_documents": "数一类单据有几张",
    "erp_call_method": "用 ERPNext 自带的只读方法分组求和",
    "preview_business_edit_card": "出确认卡，请你确认改账",
    "master_data_search": "认客户、产品、规格这些叫法",
    "business_tool": "查已登记的业务汇总",
    "original_source_read": "看查到的原图、原件",
    "readonly_compute": "把查到的数筛选、分组、求和",
    "open_view": "在你的客户端打开页面",
    "present_view": "把查到的结果显示成表格",
    "present_attachments": "在对话里显示原图、原件",
    "request_owner_confirmation": "出确认卡，请你确认改账",
    "erp_get_report_meta": "看报表有哪些筛选和栏目",
    "erp_search_reports": "找本站有哪些报表",
    "trace_document_chain": "串查一张单的上下游",
    "open_erp_view": "在你的客户端打开页面",
    "show_erp_attachments": "在对话里显示原图、原件",
    "preview_work_item_action_card": "出确认卡，请你确认怎么处理待办",
    "preview_threshold_impact": "调阈值前看看历史上会影响哪些单",
    "read_team_board": "看读单员和值班台状态",
}


def _bot_interface(symbol: str) -> Any:
    """经运行时能力登记读取通用前台团队目录，避免 platform.operations 与 platform.agent_interface 循环依赖。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.agent_interface.read", symbol)


def _load_bot_catalog() -> Any:
    return _bot_interface("load_bot_catalog")()


def _foreground_profiles() -> list[dict[str, Any]]:
    spec = _load_bot_catalog().leader()
    return [{
        "agent_id": spec.id,
        "tier": "foreground_team",
        "kind": "supervisor",
        "name": spec.name_zh,
        "duty": spec.description_zh,
        "trigger": "电脑端边栏、手机端问页、企微群问答",
        "room": "总管室",
        "figure": "director",
        "role_in_team": spec.role_in_team,
        "_bot_spec": spec,
    }]


def _all_profiles() -> list[dict[str, Any]]:
    return [*_foreground_profiles(), *_BACKGROUND_PROFILES]


def _resolve_agent_id(agent_id: str) -> str:
    clean = str(agent_id or "").strip()
    return "supervisor" if clean == "director" else clean


def _find_profile(agent_id: str) -> dict[str, Any] | None:
    resolved = _resolve_agent_id(agent_id)
    for profile in _all_profiles():
        if profile["agent_id"] == resolved:
            return profile
    return None


def _usage_ids_for(agent_id: str) -> frozenset[str]:
    # 原独立“总监”卡片已平滑收拢为总管，用量统计一并承接旧 director 历史行。
    return frozenset({"supervisor", "director"}) if agent_id == "supervisor" else frozenset({agent_id})


def _first_clause(text: str) -> str:
    """写给模型的说明只取第一句当名字：后半句多是给模型的注意事项，常带程序栏名。"""

    return re.split(r"[；：（(。]", str(text or ""), maxsplit=1)[0].strip()

_channel_cache: dict[str, Any] = {"at": 0.0, "value": None}
_channel_lock = asyncio.Lock()
_memory_cache: dict[str, tuple[float, dict[str, Any]]] = {}


# ---------------------------------------------------------------- 模型渠道


async def _probe(client: httpx.AsyncClient, base_url: str, api_key: str) -> dict[str, Any]:
    started = time.monotonic()
    try:
        response = await client.get(f"{base_url.rstrip('/')}/models",
                                    headers={"Authorization": f"Bearer {api_key}", "Accept": "application/json"})
    except httpx.HTTPError as exc:
        return {"status": "down", "status_zh": "连不上", "latency_ms": None, "models": [],
                "detail_zh": "连接超时" if isinstance(exc, httpx.TimeoutException) else "网络不通"}
    latency = int((time.monotonic() - started) * 1000)
    if response.status_code in {401, 403}:
        return {"status": "rejected", "status_zh": "钥匙被拒绝", "latency_ms": latency, "models": [],
                "detail_zh": "服务商不认这把钥匙，需要在服务商控制台换新钥匙"}
    if response.status_code >= 400:
        return {"status": "down", "status_zh": "接口报错", "latency_ms": latency, "models": [],
                "detail_zh": f"服务商返回 {response.status_code}"}
    try:
        models = sorted(str(item.get("id")) for item in response.json().get("data") or [] if isinstance(item, dict))
    except ValueError:
        models = []
    return {"status": "ok", "status_zh": "已接通", "latency_ms": latency, "models": models, "detail_zh": ""}


async def channel_status(*, force: bool = False) -> dict[str, Any]:
    """各模型渠道通不通、响应几毫秒；结果记 5 分钟，手动测速才重测。"""

    async with _channel_lock:
        cached = _channel_cache["value"]
        if cached is not None and not force and time.monotonic() - _channel_cache["at"] < CHANNEL_CACHE_SECONDS:
            return cached
        results: dict[str, Any] = {}
        async with httpx.AsyncClient(timeout=PROBE_TIMEOUT_SECONDS, trust_env=False) as client:
            async def one(channel: Any) -> None:
                if channel.channel_id == "gemini":
                    return
                if not routing.channel_configured(channel.channel_id):
                    results[channel.channel_id] = {"status": "unconfigured", "status_zh": "未配置钥匙", "latency_ms": None,
                                                   "models": [], "detail_zh": "正式机上还没有这家的钥匙"}
                    return
                if channel.channel_id == "us_gateway":
                    base, key = settings.supervisor_cliproxy_base_url, settings.supervisor_cliproxy_api_key
                else:
                    base = getattr(settings, channel.base_url_field)
                    key = getattr(settings, channel.api_key_field)
                results[channel.channel_id] = await _probe(client, str(base), str(key))

            await asyncio.gather(*(one(channel) for channel in routing.CHANNELS))
        gateway = results.get("us_gateway") or {}
        gemini_models = [model for model in gateway.get("models") or [] if routing.channel_of(model) == "gemini"]
        gpt_models = [model for model in gateway.get("models") or [] if routing.gateway_chat_channel(model) == "us_gateway"]
        if gateway.get("status") == "ok":
            results["gemini"] = ({"status": "ok", "status_zh": "已接通", "latency_ms": gateway.get("latency_ms"),
                                  "models": gemini_models, "detail_zh": ""} if gemini_models else
                                 {"status": "unconfigured", "status_zh": "网关里还没有 Gemini 授权",
                                  "latency_ms": gateway.get("latency_ms"), "models": [],
                                  "detail_zh": "美国网关已升级、可池化轮换，等 Google 会员登录或赠送密钥配进网关"})
            results["us_gateway"] = {**gateway, "models": gpt_models}
        else:
            results["gemini"] = {**gateway, "models": []} if gateway else {
                "status": "unconfigured", "status_zh": "未配置钥匙", "latency_ms": None, "models": [], "detail_zh": ""}
        value = {"checked_at": datetime.now(ZoneInfo(settings.business_timezone)).isoformat(timespec="seconds"),
                 "channels": [*(_channel_row(channel, results.get(channel.channel_id) or {}) for channel in routing.CHANNELS),
                              await _voice_row()]}
        value["by_id"] = {row["channel_id"]: row for row in value["channels"]}
        _channel_cache.update(at=time.monotonic(), value=value)
        return value


async def _voice_row() -> dict[str, Any]:
    """豆包语音（火山引擎流式识别）：手机和电脑“按住说话”用的那把钥匙，只握手不发声音。不是对话模型，不能选作主备。"""

    started = time.monotonic()
    if not settings.director_voice_enabled:
        result = {"status": "unconfigured", "status_zh": "语音没开", "latency_ms": None, "detail_zh": "正式机上语音开关是关的"}
    elif not str(settings.volcengine_asr_api_key or "").strip():
        result = {"status": "unconfigured", "status_zh": "未配置钥匙", "latency_ms": None, "detail_zh": "正式机上还没有豆包语音的钥匙"}
    else:
        try:
            await volc_asr_client.probe(api_key=settings.volcengine_asr_api_key, resource_id=settings.volcengine_asr_resource_id,
                                        url=settings.volcengine_asr_url, open_timeout=PROBE_TIMEOUT_SECONDS)
            result = {"status": "ok", "status_zh": "已接通", "latency_ms": int((time.monotonic() - started) * 1000),
                      "detail_zh": "手机和电脑按住说话转文字用"}
        except volc_asr_client.VolcAsrError as exc:
            result = ({"status": "rejected", "status_zh": "钥匙被拒绝", "latency_ms": None,
                       "detail_zh": "服务商不认这把钥匙，需要在火山引擎豆包语音控制台换新钥匙"} if exc.code == "upstream_auth" else
                      {"status": "down", "status_zh": "连不上", "latency_ms": None, "detail_zh": exc.message})
    return {"channel_id": "doubao_voice", "label": "豆包语音", "vendor": "字节跳动火山引擎", "region": "国内",
            "route_zh": "北京正式机直连官方流式识别", "configured": result["status"] != "unconfigured", **result,
            "listed_model_count": 0, "models": [], "capabilities": ["语音转文字"]}


def _channel_row(channel: Any, result: dict[str, Any]) -> dict[str, Any]:
    listed = set(result.get("models") or [])
    catalog = [model for model in routing.MODELS if model.channel_id == channel.channel_id]
    if channel.channel_id in routing.GATEWAY_CHANNELS:
        catalog.extend(routing.model_spec(model) for model in sorted(listed.difference(m.model_id for m in catalog)))
    return {
        "channel_id": channel.channel_id, "label": channel.label, "vendor": channel.vendor, "region": channel.region,
        "route_zh": channel.route_zh, "configured": result.get("status") not in (None, "unconfigured"),
        "status": result.get("status") or "unconfigured", "status_zh": result.get("status_zh") or "未配置钥匙",
        "latency_ms": result.get("latency_ms"), "detail_zh": result.get("detail_zh") or "",
        "listed_model_count": len(listed),
        "models": [_model_row(model) for model in catalog],
        "capabilities": sorted({tag for model in catalog for tag in model.tags}),
    }


def _model_row(model: Any) -> dict[str, Any]:
    channel = routing.CHANNEL_BY_ID[model.channel_id]
    return {"model_id": model.model_id, "label": model.label, "channel_id": model.channel_id,
            "channel_label": channel.label, "region": channel.region, "tags": list(model.tags),
            "vision": model.vision, "tools": model.tools, "efforts": list(model.efforts),
            "effort_options": routing.effort_options_for(model), "chinese_reasoning": model.chinese_reasoning}


# ---------------------------------------------------------------- 用量


def _sum_rows(rows: list[dict[str, Any]]) -> dict[str, Any]:
    total = {key: sum(int(row.get(key) or 0) for row in rows)
             for key in ("runs", "requests", "failed", "fallback", "input_tokens", "output_tokens", "elapsed_ms")}
    total["avg_ms"] = int(total["elapsed_ms"] / total["requests"]) if total["requests"] else None
    total["last_at"] = max((str(row.get("last_at") or "") for row in rows), default="") or None
    return total


def usage_report(days: int = 7) -> dict[str, Any]:
    stored = routing.usage_days(days)
    today = routing.business_day()
    rows: list[dict[str, Any]] = []
    for day, agents in sorted(stored.items(), reverse=True):
        for agent_id, models in agents.items():
            for model_id, values in (models or {}).items():
                spec = routing.model_spec(model_id)
                rows.append({
                    "day": day, "agent_id": agent_id,
                    "agent_name": routing.AGENT_ROUTE_BY_ID[agent_id].name_zh if agent_id in routing.AGENT_ROUTE_BY_ID else "其他后台调用",
                    "model_id": model_id, "model_label": spec.label,
                    "channel_label": routing.CHANNEL_BY_ID[spec.channel_id].label,
                    **{key: int(values.get(key) or 0) for key in ("runs", "requests", "failed", "fallback",
                                                                  "input_tokens", "output_tokens", "elapsed_ms")},
                    "avg_ms": int(int(values.get("elapsed_ms") or 0) / int(values.get("requests") or 1)) if values.get("requests") else None,
                    "last_at": values.get("last_at"),
                })
    return {"today": today, "days": days, "started_on": routing.USAGE_STARTED_ON, "rows": rows,
            "today_total": _sum_rows([row for row in rows if row["day"] == today]),
            "period_total": _sum_rows(rows)}


def _agent_usage(report: dict[str, Any], agent_id: str) -> dict[str, Any]:
    ids = _usage_ids_for(agent_id)
    mine = [row for row in report["rows"] if row["agent_id"] in ids]
    return {"today": _sum_rows([row for row in mine if row["day"] == report["today"]]), "week": _sum_rows(mine)}


def _recent_runs(agent_id: str, limit: int = 20) -> list[dict[str, Any]]:
    """这位助手最近几次请求：时刻、关联号（会话、批次或任务）、成败、耗时、用字、费用。
    订阅模型和不知道单价的费用给 None，页面写“未知”，不拿订阅用量冒充金额。"""
    ids = _usage_ids_for(agent_id)
    rows = []
    for item in routing.usage_recent():
        if item.get("agent_id") not in ids:
            continue
        model_id = str(item.get("model") or "")
        rows.append({**{key: item.get(key) for key in ("at", "ref", "ok", "fallback", "elapsed_ms",
                                                         "input_tokens", "output_tokens")},
                     "model_label": routing.model_spec(model_id).label,
                     "cost_usd": routing.per_use_cost_usd(model_id, int(item.get("input_tokens") or 0),
                                                          int(item.get("output_tokens") or 0))})
        if len(rows) >= limit:
            break
    return rows


# ---------------------------------------------------------------- 提示词、工具、记忆（取自线上运行时）


def _literal_strings(path: Path, function_name: str) -> list[str]:
    """读一个函数里赋给 ``instructions`` 的字面原文（f 字符串里的变量写成〔说明〕占位）。"""

    tree = ast.parse(path.read_text(encoding="utf-8"))
    found: list[str] = []

    def text(node: ast.AST) -> str:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return node.value
        if isinstance(node, ast.JoinedStr):
            return "".join(text(part) if isinstance(part, ast.Constant) else f"〔{ast.unparse(part.value)}〕"
                           for part in node.values)
        if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
            return text(node.left) + text(node.right)
        return ""

    for function in ast.walk(tree):
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)) and function.name == function_name:
            for node in ast.walk(function):
                if isinstance(node, ast.Assign) and any(isinstance(t, ast.Name) and t.id == "instructions" for t in node.targets):
                    value = text(node.value)
                    if value:
                        found.append(value)
                elif isinstance(node, ast.keyword) and node.arg == "instructions":
                    value = text(node.value)
                    if value:
                        found.append(value)
    return found


def _visual_prompts() -> list[dict[str, str]]:
    from backend.modules.platform.agent_runtime.public import visual_prompt_source

    path = Path(visual_prompt_source())
    tree = ast.parse(path.read_text(encoding="utf-8"))
    prompts: list[dict[str, str]] = []
    for function in tree.body:
        if isinstance(function, (ast.FunctionDef, ast.AsyncFunctionDef)):
            for value in _literal_strings(path, function.name):
                title = "放大区域重读" if "唯一 target" in value else "整页盲读"
                if all(item["text"] != value for item in prompts):
                    prompts.append({"title": f"{title}（线上原文）", "text": value})
    return sorted(prompts, key=lambda item: not item["title"].startswith("整页"))


def _office_prompts() -> list[dict[str, str]]:
    from backend.modules.platform.evidence.public import office_classification_prompt_source

    return [{"title": "文件分类（线上原文，〔企业配置〕处按企业配置填入）", "text": re.sub(r"〔[^〕]*〕", "〔企业配置〕", value)}
            for value in _literal_strings(Path(office_classification_prompt_source()), "classify")]


def _bot_tools(tool_surface: tuple[str, ...] | list[str], *, include_edit_preview: bool = True) -> list[dict[str, Any]]:
    tools = []
    for name in tool_surface:
        if not include_edit_preview and name == "preview_business_edit_card":
            continue
        is_confirm = name == "preview_business_edit_card"
        tools.append({
            "name": name,
            "label": _TOOLS_ZH.get(name, name),
            "access": "只出确认卡" if is_confirm else "只读",
            "boundary": ("改账要你在确认卡上点确认，用你的登录身份执行" if is_confirm else "只读 ERPNext 账号，不写账"),
        })
    return tools


async def _foreground_bot_prompts(spec: Any) -> list[dict[str, str]]:
    compose = _bot_interface("compose_bot_instructions")
    load_ctx = _bot_interface("load_site_readonly_context")
    try:
        site_ctx, rules = await load_ctx()
    except Exception:  # noqa: BLE001 - ERPNext 读不到时仍展示岗位说明和通用口径
        logger.warning("bot site context unavailable for agent team page agent=%s", spec.id, exc_info=True)
        site_ctx, rules = "", ()
    text = compose(spec, site_context=site_ctx, enterprise_rules=rules)
    return [{"title": f"{spec.name_zh}岗位说明（线上原文）", "text": text}]


def _reader_profile(agent_name: str) -> dict[str, Any]:
    from backend.modules.platform.agent_runtime.public import SERVER_ONLY_RECORD_TYPES, list_runtime_record_specs, simple_reader_runtime

    simple_reader = simple_reader_runtime()
    tools = [{"name": name, "label": _TOOLS_ZH.get(name, name), "access": "只读",
              "boundary": "读单专用 ERPNext 账号，只读"} for name in simple_reader.ERP_READ_TOOLS]
    tools.append({"name": "view_source", "label": _TOOLS_ZH["view_source"], "access": "只读",
                  "boundary": "只能看本批来源"})
    tools.append({"name": "submit_preview", "label": "交本批要做的命令去预览（只预览不执行）", "access": "只预览",
                  "boundary": "正式写账由各单据的负责方预览、执行、回读"})
    records = [{"record_type": spec.record_type, "label": _first_clause(spec.prompt_description_zh),
                "effect_zh": {"write": "预览后交负责方写账", "context": "只作参考", "ignore": "不记账"}.get(spec.effect, spec.effect)}
               for spec in list_runtime_record_specs(agent_name=agent_name)
               if spec.record_type not in {"ignore", "source_reference"} and spec.record_type not in SERVER_ONLY_RECORD_TYPES]
    return {
        "prompts": [{"title": "业务规矩、读单步骤和单据栏目（线上原文）", "text": simple_reader.simple_reader_instructions(agent_name)}],
        "tools": tools, "records": records,
        "limits_zh": f"一批最多查账 {simple_reader.MAX_ERP_CALLS} 次，限时 {int(simple_reader.DEADLINE_SECONDS // 60)} 分钟",
    }


def _brief_readonly_tools() -> list[dict[str, Any]]:
    leader = _load_bot_catalog().leader()
    return _bot_tools(leader.tool_surface, include_edit_preview=False)


async def _memory(profile: dict[str, Any]) -> dict[str, Any]:
    agent_id = profile["agent_id"]
    if profile["kind"] != "reader":
        notes = {
            "supervisor": "按登录人持久会话续接上下文；不沉淀人工纠错经验。",
            # 总监简报只存进程共用缓存、不接人工纠错评论，每轮按当下事项重算。
            "brief": "每次按当前事项重新复核，不沉淀纠错经验。",
            "visual": "只看原图独立读，刻意不带任何记忆，避免先入为主。",
            "office": "按企业配置的单据类型和批次格式分类，不沉淀纠错经验。",
        }
        return {"kind": "none", "total": 0, "confirmed": 0, "items": [], "note_zh": notes.get(profile["kind"], "")}
    cached = _memory_cache.get(agent_id)
    if cached and time.monotonic() - cached[0] < MEMORY_CACHE_SECONDS:
        return cached[1]
    from backend.modules.platform.agent_runtime.public import list_matching_experiences, experience_order_key

    try:
        events = await list_matching_experiences(agent_name=agent_id, source_kind=profile["source_kind"])
    except Exception:  # noqa: BLE001
        logger.warning("agent team memory read failed agent=%s", agent_id, exc_info=True)
        return {"kind": "review_experience", "total": None, "confirmed": None, "items": [],
                "note_zh": "纠错经验暂时读不到（ERPNext 连不上），稍后再看"}
    retracted = {event.invalidates_event_id for event in events if event.invalidates_event_id}
    live = [event for event in events if not event.invalidates_event_id and event.event_id not in retracted]
    items = []
    for event in sorted(live, key=experience_order_key, reverse=True)[:30]:
        try:
            values = json.loads(event.confirmed_values_json or "{}")
            originals = json.loads(event.source_original_values_json or "{}")
        except ValueError:
            values, originals = {}, {}
        changes = [{"field": path, "value": _short(values[path]),
                    "before": _short(originals[path]) if path in originals else None} for path in list(values)[:6]]
        items.append({
            "event_id": event.event_id, "at": event.created_at.isoformat(timespec="minutes") if event.created_at else None,
            "record_type": event.record_type,
            "truth_zh": "人工改过，以后照这个读" if event.truth_status == "confirmed" and event.resolution_kind == "field_corrected"
            else "人工确认，以后照这个读" if event.truth_status == "confirmed" else "只留记录，不当真值",
            "changes": changes, "more": max(0, len(values) - 6),
        })
    value = {"kind": "review_experience", "total": len(live),
             "confirmed": sum(1 for event in live if event.truth_status == "confirmed"), "items": items,
             "note_zh": "来自每次人工纠正，挂在 ERPNext 原消息的评论上；读同类来源时会带给助手参考。"}
    _memory_cache[agent_id] = (time.monotonic(), value)
    return value


def _short(value: Any) -> str:
    text = value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)
    return text if len(text) <= 80 else text[:80] + "…"


# ---------------------------------------------------------------- 对外读口


def _route_view(agent_id: str, channels: dict[str, Any]) -> dict[str, Any]:
    route = routing.effective_route(agent_id)
    spec = routing.AGENT_ROUTE_BY_ID[agent_id]
    by_id = channels.get("by_id") or {}

    def model_view(model_id: str | None) -> dict[str, Any] | None:
        if not model_id:
            return None
        model = routing.model_spec(model_id)
        channel = by_id.get(model.channel_id) or {}
        return {**_model_row(model), "channel_status": channel.get("status") or "unconfigured",
                "channel_status_zh": channel.get("status_zh") or "未配置钥匙"}

    options = []
    for model in routing.available_models(agent_id, _gateway_models_from(channels)):
        channel = by_id.get(model.channel_id) or {}
        options.append({**_model_row(model), "selectable": routing.channel_configured(model.channel_id),
                        "channel_status": channel.get("status") or "unconfigured",
                        "channel_status_zh": channel.get("status_zh") or "未配置钥匙"})
    return {"digest": route["digest"], "primary": model_view(route["primary_model"]), "fallback": model_view(route["fallback_model"]),
            "customized": route["customized"], "updated_at": route["updated_at"], "updated_by": route["updated_by"],
            "default_primary_model": route["default_primary_model"], "default_fallback_model": route["default_fallback_model"],
            "reasoning_effort": route["reasoning_effort"], "default_reasoning_effort": route["default_reasoning_effort"],
            "effort_switchable": spec.switchable,
            "switchable": spec.switchable, "options": options,
            "requirement_zh": "要能看图、能调用查账工具" if spec.needs_vision and spec.needs_tools
            else "要能看图（只接美国网关和 Kimi）" if spec.needs_vision else "要能调用查账工具" if spec.needs_tools
            else "跟美国网关主模型走"}


def _gateway_models_from(channels: dict[str, Any]) -> tuple[str, ...]:
    return tuple(
        model["model_id"] for channel_id, row in (channels.get("by_id") or {}).items()
        if channel_id in routing.GATEWAY_CHANNELS for model in row.get("models") or []
    )


def _agent_name(profile: dict[str, Any]) -> str:
    if profile.get("name"):
        return str(profile["name"])
    agent_id = profile["agent_id"]
    return routing.AGENT_ROUTE_BY_ID[agent_id].name_zh if agent_id in routing.AGENT_ROUTE_BY_ID else agent_id


def _place(profile: dict[str, Any]) -> dict[str, str]:
    return {"room": str(profile.get("room") or _agent_name(profile)), "figure": str(profile.get("figure") or "plain")}


def agent_activity() -> dict[str, Any]:
    """谁正在干什么（页面看得见时每 10 秒读一次）：只读运行时记下的那份小文件，不查库、不重算。"""

    from backend.modules.platform.agent_runtime.public import agent_activity as activity

    profiles = _all_profiles()
    running = activity.current()
    idle = {"busy": False, "text": "", "step": None, "steps": [], "started_at": None}
    # 看图复核、办公归档的发送口不记开工收工（复核的调用口在读单指纹里，不为页面去动它），
    # 两分钟内问过模型就算在干活。
    # 总监简报的发送口同样不写开工收工状态，只记模型用量，因此一并按两分钟内问过模型算在干活。
    recent: dict[str, Any] = {}
    now = datetime.now(ZoneInfo(settings.business_timezone))
    today_rows = usage_report(1)["rows"]
    for agent_id in (profile["agent_id"] for profile in profiles if profile["kind"] in {"visual", "office", "brief"}):
        last = max((str(row.get("last_at") or "") for row in today_rows if row["agent_id"] == agent_id), default="")
        try:
            fresh = bool(last) and (now - datetime.fromisoformat(last)).total_seconds() < RECENT_SECONDS
        except ValueError:
            fresh = False
        if fresh:
            recent[agent_id] = {**idle, "busy": True, "text": "正在干活", "started_at": last}

    def _state_for(agent_id: str) -> dict[str, Any]:
        if agent_id in running:
            return running[agent_id]
        if agent_id == "supervisor" and "director" in running:
            return running["director"]
        return recent.get(agent_id, idle)

    return {"at": now.isoformat(timespec="seconds"),
            "agents": {profile["agent_id"]: _state_for(profile["agent_id"]) for profile in profiles}}


async def agent_team_overview() -> dict[str, Any]:
    channels = await channel_status()
    report = usage_report(7)
    activity = agent_activity()["agents"]
    profiles = _all_profiles()
    agents = []
    for profile in profiles:
        agent_id = profile["agent_id"]
        memory = await _memory(profile)
        spec = profile.get("_bot_spec")
        try:
            if spec is not None:
                tool_count = len(spec.tool_surface)
            elif profile["kind"] == "reader":
                tool_count = len(_reader_profile(agent_id)["tools"])
            elif profile["kind"] == "brief":
                tool_count = len(_brief_readonly_tools())
            elif profile["kind"] == "visual":
                tool_count = 1
            else:
                tool_count = 0
        except Exception:  # noqa: BLE001
            logger.warning("agent team tool count failed agent=%s", agent_id, exc_info=True)
            tool_count = None
        row: dict[str, Any] = {
            "agent_id": agent_id,
            "tier": profile["tier"],
            "kind": profile["kind"],
            "name": _agent_name(profile),
            "duty": profile["duty"],
            "trigger": profile["trigger"],
            **_place(profile),
            "activity": activity.get(agent_id),
            "route": _route_view(agent_id, channels),
            "tool_count": tool_count,
            "memory_count": memory.get("total"),
            "usage": _agent_usage(report, agent_id),
        }
        row["readiness"] = _readiness(row)
        if spec is not None:
            row["role_in_team"] = spec.role_in_team
        agents.append(row)
    connected = [row for row in channels["channels"] if row["status"] == "ok"]
    with_fallback = [agent for agent in agents if agent["route"]["fallback"]]
    return {"agents": agents, "channels": channels, "usage": report,
            "summary": {"agent_count": len(agents), "today_runs": report["today_total"]["runs"],
                        "today_requests": report["today_total"]["requests"],
                        "today_tokens": report["today_total"]["input_tokens"] + report["today_total"]["output_tokens"],
                        "fallback_ready": len(with_fallback), "today_fallback": report["today_total"]["fallback"],
                        "channels_connected": len(connected), "channels_total": len(channels["channels"])},
            "can_edit_hint_zh": "电脑端所有者账号可改主备模型和思考等级；只读账号和手机端只能查看。"}


def _readiness(row: dict[str, Any]) -> dict[str, bool | None]:
    """控制台四态（三方合议 6.3：区分已装、已授权、已收到、能办结）：

    已装＝在岗位清单里；已授权＝主模型渠道配了钥匙且通；已收到＝今天有请求；能办结＝今天至少一次成功。
    读不到的写空，不写成“没有”。"""
    primary = (row.get("route") or {}).get("primary") or {}
    today = (row.get("usage") or {}).get("today") or {}
    requests = today.get("requests")
    return {"installed": True,
            "authorized": primary.get("channel_status") == "ok" if primary else None,
            "received": (requests > 0) if isinstance(requests, int) else None,
            "completable": (requests - int(today.get("failed") or 0) > 0) if isinstance(requests, int) else None}


def role_templates(claims: Any) -> dict[str, Any]:
    """可复制的通用岗位模板：工具＝模板上限 ∩ 站点启用 ∩ 本人权限（服务端算），只开放模板已有的定时项。

    复制出来的岗位存进本公司配置便笺（``company_settings`` 的 roles），经预演、本人采用才生效；不加画布、递归代理或脚本调度。"""
    from .company_settings import tool_permitted

    permitted = tool_permitted(claims if isinstance(claims, dict) else {})
    rows = []
    for spec in _load_bot_catalog().list_specs():
        tools = [tool for tool in spec.tool_surface if permitted(tool)]
        rows.append({"template": spec.id, "name": spec.name_zh, "duty": spec.description_zh,
                     "tools": [{"name": tool, "label": _TOOLS_ZH.get(tool, tool)} for tool in tools],
                     "schedules": []})
    return {"templates": rows}


async def agent_profile(agent_id: str) -> dict[str, Any]:
    profile = _find_profile(agent_id)
    if profile is None:
        raise KeyError(agent_id)
    resolved_id = profile["agent_id"]
    channels = await channel_status()
    kind = profile["kind"]
    spec = profile.get("_bot_spec")
    prompts: list[dict[str, str]] = []
    tools: list[dict[str, Any]] = []
    records: list[dict[str, Any]] = []
    limits = ""
    try:
        if spec is not None:
            prompts = await _foreground_bot_prompts(spec)
            tools = _bot_tools(spec.tool_surface, include_edit_preview=True)
            limits = "按设备间主备模型与思考等级调度；仅只读查账或出改账确认卡，不静默写账"
        elif kind == "reader":
            reader = _reader_profile(resolved_id)
            prompts, tools, records, limits = reader["prompts"], reader["tools"], reader["records"], reader["limits_zh"]
        elif kind == "brief":
            # 通用层不引企业定制模块，用占位身份句直取线上简报指令原文；复核工具同源取通用只读查账工具。
            from . import director_brief

            prompts = [{"title": "简报提示词（线上原文，企业身份句处为占位）",
                        "text": director_brief._director_brief_instructions(
                            types.SimpleNamespace(identity_line="〔企业配置的身份句〕"))}]
            tools = _brief_readonly_tools()
            limits = f"一次简报限时 {settings.dashboard_director_brief_timeout_seconds} 秒；建议只存进大屏简报，不改账"
        elif kind == "visual":
            prompts = _visual_prompts()
            tools = [{"name": "request_source_regions", "label": "整页看不清某个字段时，请求放大原图的一块区域再读",
                      "access": "只读", "boundary": "只能看这一张原图，看不到主读值和账上数据"}]
        # 办公归档按显式种类匹配，避免新增助手种类时误落进归档档案。
        elif kind == "office":
            prompts = _office_prompts()
            tools = []
            limits = "分类结果由同步程序挂附件、建值班提醒；模型自己不写账"
    except Exception:  # noqa: BLE001
        logger.warning("agent team profile read failed agent=%s", resolved_id, exc_info=True)
    report = usage_report(7)
    usage_ids = _usage_ids_for(resolved_id)
    result: dict[str, Any] = {
        "agent_id": resolved_id,
        "tier": profile["tier"],
        "kind": kind,
        "name": _agent_name(profile),
        "duty": profile["duty"],
        "trigger": profile["trigger"],
        **_place(profile),
        "route": _route_view(resolved_id, channels),
        "prompts": prompts,
        "tools": tools,
        "records": records,
        "limits_zh": limits,
        "memory": await _memory(profile),
        "usage": {**_agent_usage(report, resolved_id), "recent": _recent_runs(resolved_id)},
        "usage_rows": [row for row in report["rows"] if row["agent_id"] in usage_ids],
    }
    if spec is not None:
        result["role_in_team"] = spec.role_in_team
    return result


async def save_agent_route(agent_id: str, *, primary_model: str, fallback_model: str | None, actor: str,
                           **effort: Any) -> dict[str, Any]:
    """``effort`` 只在页面带了思考等级时传 ``reasoning_effort``；没带就保留原来定的那一档。"""

    resolved_id = _resolve_agent_id(agent_id)
    channels = await channel_status()
    await asyncio.to_thread(routing.save_route, resolved_id, primary_model=primary_model, fallback_model=fallback_model,
                            actor=actor, gateway_models=_gateway_models_from(channels), **effort)
    return {"agent_id": resolved_id, "route": _route_view(resolved_id, channels)}


async def reset_agent_route(agent_id: str, *, expected_digest: str) -> dict[str, Any]:
    resolved_id = _resolve_agent_id(agent_id)
    channels = await channel_status()
    await asyncio.to_thread(routing.reset_route, resolved_id, expected_digest=expected_digest)
    return {"agent_id": resolved_id, "route": _route_view(resolved_id, channels)}


# ---------------------------------------------------------------- 总管任务板：读单员、值班台在干什么（只读）

# 三方合议 6.3“一个任务板、两种信息”：团队页和总管问答读这同一份。读单员和值班台各认自己的任务名心跳，
# 绝不拿值班心跳冒充读单成功；过期给最后时间，没记过写“尚无回报”，读不到的栏给空，不写成零；
# 只给有处理待办权限（messages.review）的人看，不带原话、别家公司、密钥和内部错误栈。
STALE_AFTER_SECONDS = 600
_BLOCKED_ZH = {
    "budget": "额度未核实或已用完，没调用模型",
    "task_permission": "任务权限待配置",
    "task_unavailable": "任务服务连续失败，已停",
    "configuration": "通道或任务配置待核对",
    "no_progress": "同一件三次没推进，等人核实",
    "probe_failed": "任务服务暂时不通，正在退避重试",
    "control_unreadable": "值班开关读不到，先停领新件",
    "reader_failed": "上一轮读单没成功",
    "discovery_failed": "上一轮没跑通",
}


def can_view_team_board(claims: Any) -> bool:
    granted = set((claims or {}).get("permissions") or ()) if isinstance(claims, dict) else set()
    return bool(granted & {"*", "messages.review"})


def _iso(value: Any) -> str | None:
    # 心跳时刻存的是不带时区的 UTC：带上 +00:00 再给页面，免得被当成北京时间。
    if isinstance(value, datetime):
        return (value if value.tzinfo else value.replace(tzinfo=ZoneInfo("UTC"))).isoformat()
    return str(value) if value else None


def _stale(observed: Any, now: datetime) -> bool | None:
    if not isinstance(observed, datetime):
        return None
    moment = observed if observed.tzinfo else observed.replace(tzinfo=ZoneInfo("UTC"))
    return (now - moment).total_seconds() > STALE_AFTER_SECONDS


async def _quiet(label: str, reader: Any, unreadable: list[str]) -> Any:
    try:
        value = reader()
        return await value if asyncio.iscoroutine(value) else value
    except Exception:  # noqa: BLE001  # 读不到就留空并记下哪项没读到，不把错误栈带给页面或模型
        logger.warning("team board read failed: %s", label, exc_info=True)
        unreadable.append(label)
        return None


def _requests_today(report: dict[str, Any], agent_id: str) -> int:
    return sum(int(row.get("requests") or 0) for row in report["rows"]
               if row["day"] == report["today"] and row["agent_id"] == agent_id)


async def team_job_board(db: Any, claims: Any) -> dict[str, Any]:
    """读单员与值班台各一行：``{job, label, last_success_at, observed_at, stale, open_count, active_item,
    blocked_reason, usage_today, limit, as_of}``。"""
    from backend.modules.platform.agent_runtime.public import read_cloud_duty_status, read_duty_control, read_job_heartbeats
    from backend.modules.platform.message_operations.public import duty_board_open_tasks

    now = datetime.now(ZoneInfo("UTC"))
    as_of = now.isoformat(timespec="seconds")
    if not can_view_team_board(claims):
        return {"as_of": as_of, "jobs": [], "hidden": True}
    unreadable: list[str] = []
    beats = await _quiet("心跳", read_job_heartbeats, unreadable) or {}
    report = await _quiet("用量", lambda: usage_report(1), unreadable)
    used = sum(int(row.get("requests") or 0) for row in report["rows"] if row["day"] == report["today"]) if report else None
    jobs = []
    if settings.generic_runtime:
        from backend.modules.platform.source_ingress.public import message_store

        beat = beats.get("generic_reader")
        pending = await _quiet("待读件数", lambda: message_store.count_messages(states=["agent_pending"]), unreadable)
        failure = (beat or {}).get("consecutive_failures")
        jobs.append({
            "job": "reader", "label": "读单员",
            "last_success_at": _iso((beat or {}).get("last_success_at")), "observed_at": _iso((beat or {}).get("updated_at")),
            "stale": _stale((beat or {}).get("updated_at"), now), "open_count": pending, "active_item": None,
            "blocked_reason": (f"连续 {failure} 轮没成功" if failure else None) if beat else ("尚无回报" if "心跳" not in unreadable else None),
            "usage_today": (_requests_today(report, "generic_reader") + _requests_today(report, "generic-reader")) if report else None, "limit": None, "as_of": as_of,
        })
    beat = beats.get("duty_desk_consumer")
    status = await _quiet("值班状态", read_cloud_duty_status, unreadable) or {}
    open_tasks = await _quiet("值班在办", lambda: duty_board_open_tasks(db), unreadable)
    reason = _BLOCKED_ZH.get(str(status.get("failure_category") or "")) if status.get("status") in {"blocked", "error"} else None
    control = None
    if settings.generic_runtime:
        control = await _quiet("值班开关", read_duty_control, unreadable)
        if control is None:
            reason = _BLOCKED_ZH["control_unreadable"]
        elif control["state"] == "paused":
            reason = f"已暂停领新件（{control.get('signer') or '签发人未记'}）"
    if beat is None and not reason and "心跳" not in unreadable:
        reason = "尚无回报"
    assignment = status.get("assignment") if status.get("status") == "running" else None
    jobs.append({
        "job": "duty_desk", "label": "值班台",
        "last_success_at": _iso((beat or {}).get("last_success_at")), "observed_at": _iso((beat or {}).get("updated_at")),
        "stale": _stale((beat or {}).get("updated_at"), now),
        "open_count": len(open_tasks) if isinstance(open_tasks, list) else None,
        "active_item": {"task_id": str(assignment[0])} if isinstance(assignment, list) and assignment else None,
        "blocked_reason": reason,
        "usage_today": _requests_today(report, "duty-desk") if report else None, "limit": None, "as_of": as_of,
        **({"control_state": control["state"]} if control else {}),
    })
    from .external_sync_service import build_external_sync_status_payload

    statuses, rows = await _channel_rows(now, as_of, unreadable)
    jobs.extend(rows)
    ext_payload = await _quiet("连接器状态", lambda: build_external_sync_status_payload(db), unreadable)
    extra = {
        "channels": statuses,
        "connector_hub": (ext_payload or {}).get("connector_hub"),
    }
    return {"as_of": as_of, "jobs": jobs, "company_requests_today": used, "unreadable": unreadable, **extra}


async def _channel_rows(now: datetime, as_of: str, unreadable: list[str]) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """收件渠道：``channels`` 四个渠道全列（未配置已禁用 / 已授权就绪 / 异常和上次成功时间）；
    任务板只给已配置的渠道各加一行，排在读单员和值班台之后。只读本机渠道状态和待取原件数；渠道不调模型，今天请求记 0。"""
    from backend.modules.platform.source_ingress.public import intake_channel_status, message_store

    statuses = await _quiet("渠道状态", intake_channel_status, unreadable) or []
    rows = []
    for row in statuses:
        if row["state"] == "disabled" and row.get("reason") == "未配置已禁用":
            continue
        found = await _quiet(f"{row['label']}待取原件", lambda channel=row["channel"]:
                             message_store.pending_channel_messages(channel), unreadable)
        rows.append({
            "job": f"channel_{row['channel']}", "label": row["label"],
            "last_success_at": row.get("last_success_at"), "observed_at": row.get("updated_at"),
            "stale": _stale(_parse_time(row.get("updated_at")), now),
            "open_count": len(found) if isinstance(found, list) else None, "active_item": None,
            "blocked_reason": row.get("reason"), "usage_today": 0, "limit": None, "as_of": as_of,
        })
    return statuses, rows


def _parse_time(value: Any) -> datetime | None:
    try:
        return datetime.fromisoformat(str(value)) if value else None
    except ValueError:
        return None
