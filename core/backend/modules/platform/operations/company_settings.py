"""每家公司一份私有配置便笺（三方合议 4.4“配置放哪里、怎么退、怎样试”）。

为什么这样放：客户可调的非原生短配置（启用哪些功能、哪个连接给哪个岗位、从模板复制的岗位、模型路由引用、少量默认值）
需要随账本备份、能看改动、能退回，又不能各进程各拿写钥匙。所以存成 ERPNext 一份私有 Note（复用
``ErpClient.private_note_state``，原生版本校验、track_changes 留版本），键 ``bizhub:company-settings:<公司>``，
只由后台固定服务身份读写；换管理员不换便笺所有者。真实经办人、原因和前后摘要另由本人会话记在审批待办下，
两步有一步没成就报“未闭合”，绝不把服务身份当审批人。

阈值、别名、公共厂规已有正式记录的留在原位（阈值便笺、BizHub Vocabulary、System Settings 人工段），这里不重复存。
配置里不许有账号密钥、原件、设备码或脚本；未知栏、越权工具、跨公司引用、重复绑定、非法日期和超范围值一律拒收。
"""

from __future__ import annotations

from datetime import date, timedelta
import hashlib
import json
import re
from typing import Any, Callable, Mapping

from backend.config import settings

SCHEMA = "company_settings.v1"
NOTE_TITLE = "公司配置（BizHub 后台维护）"
_TOP = frozenset({"schema", "company", "industry", "enabled_features", "channel_bindings", "roles",
                  "model_route_refs", "defaults", "approval_ref"})
_BINDING = frozenset({"connection_ref", "scope_ref", "role"})
_ROLE = frozenset({"template", "label", "instructions", "knowledge_refs", "allowed_actions", "schedule_ref"})
# 默认值只收这几项，范围写死：防误填成离谱的值（所有者 12-12 合议定“超范围值拒收”）。
_DEFAULTS = {"go_live_date": "date", "daily_reread_limit": (0, 500), "review_confirm_days": (0, 365)}
_BUILTIN_ROLES = frozenset({"reader", "duty_desk", "supervisor"})
_SECRET_KEY = re.compile(r"pass(word|wd)?|secret|token|api[_-]?key|private[_-]?key|credential|cookie|device[_-]?(code|id)", re.I)
_SECRET_VALUE = re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY|\bsk-[A-Za-z0-9_-]{16,}|\bey[A-Za-z0-9_-]{20,}\.[A-Za-z0-9_-]{10,}")
_SCRIPT_VALUE = re.compile(r"<script|#!/|\beval\s*\(|\bexec\s*\(|\bimport\s+os\b|\bsubprocess\b", re.I)
_REF = re.compile(r"^[A-Za-z0-9一-鿿][A-Za-z0-9一-鿿 ._:/-]{0,139}$")


class CompanySettingsError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


def note_key(company: str | None = None) -> str:
    return f"bizhub:company-settings:{company or settings.erpnext_company}"


def digest(config: Mapping[str, Any] | None) -> str:
    return hashlib.sha256(json.dumps(dict(config or {}), ensure_ascii=False, sort_keys=True,
                                     separators=(",", ":")).encode()).hexdigest()


def _reject(code: str, message: str) -> None:
    raise CompanySettingsError(code, message)


def _walk(value: Any, path: str = "") -> None:
    """全树扫一遍：键名或取值像密钥、设备码、脚本的都拒收。"""
    if isinstance(value, Mapping):
        for key, item in value.items():
            if _SECRET_KEY.search(str(key)):
                _reject("secret_field", f"配置里不能放密钥或设备码（{path}{key}）")
            _walk(item, f"{path}{key}.")
    elif isinstance(value, list):
        for index, item in enumerate(value):
            _walk(item, f"{path}{index}.")
    elif isinstance(value, str):
        if _SECRET_VALUE.search(value):
            _reject("secret_value", f"配置里不能放密钥（{path.rstrip('.')}）")
        if _SCRIPT_VALUE.search(value):
            _reject("script_value", f"配置里不能放脚本（{path.rstrip('.')}）")


def _text(value: Any, name: str, limit: int, *, required: bool = False) -> str:
    if value is None and not required:
        return ""
    if not isinstance(value, str) or (required and not value.strip()) or len(value) > limit:
        _reject("invalid_value", f"{name} 要填 1~{limit} 字")
    return value.strip()


def _refs(value: Any, name: str) -> list[str]:
    if value in (None, []):
        return []
    if not isinstance(value, list) or len(value) > 50 or not all(isinstance(ref, str) and _REF.match(ref) for ref in value):
        _reject("invalid_ref", f"{name} 只能是引用名列表")
    if len(set(value)) != len(value):
        _reject("duplicate_ref", f"{name} 有重复")
    return list(value)


def _known(obj: Any, allowed: frozenset[str], name: str) -> Mapping[str, Any]:
    if not isinstance(obj, Mapping):
        _reject("invalid_value", f"{name} 格式不对")
    unknown = sorted(set(obj) - allowed)
    if unknown:
        _reject("unknown_field", f"{name} 里有不认识的栏：{', '.join(unknown)}")
    return obj


def validate(config: Any, *, templates: Mapping[str, Mapping[str, Any]], features: frozenset[str],
             companies: frozenset[str], route_ids: frozenset[str], permitted_tools: frozenset[str]) -> dict[str, Any]:
    """校验一份完整配置，返回规范化后的那份。

    ``templates``：可复制的岗位模板 ``{id: {"tools": 工具上限, "schedules": 模板已有定时项}}``；
    ``permitted_tools``：本人权限允许的工具。岗位工具 = 模板上限 ∩ 站点启用 ∩ 本人权限，多要一个就拒收。"""
    _walk(config)
    top = _known(config, _TOP, "配置")
    if top.get("schema", SCHEMA) != SCHEMA:
        _reject("schema_unknown", "配置版本不认识，请先升级")
    company = top.get("company")
    if company != settings.erpnext_company:
        _reject("cross_company", "只能配置本公司")
    out: dict[str, Any] = {"schema": SCHEMA, "company": company}
    if top.get("industry") is not None:
        out["industry"] = _text(top["industry"], "行业", 40)
    feats = _refs(top.get("enabled_features"), "启用功能")
    if set(feats) - features:
        _reject("feature_unknown", f"本站没有这些功能：{', '.join(sorted(set(feats) - features))}")
    out["enabled_features"] = feats
    roles: list[dict[str, Any]] = []
    labels: set[str] = set()
    for raw in top.get("roles") or []:
        role = _known(raw, _ROLE, "岗位")
        template = templates.get(str(role.get("template") or ""))
        if template is None:
            _reject("template_unknown", "岗位只能从已有模板复制")
        label = _text(role.get("label"), "岗位名称", 40, required=True)
        if label in labels or label in _BUILTIN_ROLES:
            _reject("duplicate_label", f"岗位名称重复：{label}")
        labels.add(label)
        ceiling = frozenset(template["tools"]) & permitted_tools
        wanted = role.get("allowed_actions")
        wanted = sorted(ceiling) if wanted is None else _refs(wanted, "岗位工具")
        if set(wanted) - ceiling:
            _reject("tool_not_permitted", f"岗位“{label}”多要了工具：{', '.join(sorted(set(wanted) - ceiling))}")
        schedule = role.get("schedule_ref")
        if schedule is not None and schedule not in template["schedules"]:
            _reject("schedule_unknown", "只能选模板已有的定时项")
        roles.append({"template": role["template"], "label": label,
                      "instructions": _text(role.get("instructions"), "工作说明", 4000),
                      "knowledge_refs": _refs(role.get("knowledge_refs"), "知识"),
                      "allowed_actions": sorted(wanted), "schedule_ref": schedule})
    out["roles"] = roles
    bindings, seen = [], set()
    for raw in top.get("channel_bindings") or []:
        binding = _known(raw, _BINDING, "渠道绑定")
        conn = _text(binding.get("connection_ref"), "连接", 140, required=True)
        scope = _text(binding.get("scope_ref"), "范围", 140, required=True)
        role = _text(binding.get("role"), "岗位", 40, required=True)
        if role not in labels | _BUILTIN_ROLES:
            _reject("role_unknown", f"渠道绑定到了不存在的岗位：{role}")
        if (conn, scope) in seen:
            _reject("duplicate_binding", "同一连接同一范围绑了两次，不能自动挑一个")
        seen.add((conn, scope))
        bindings.append({"connection_ref": conn, "scope_ref": scope, "role": role})
    out["channel_bindings"] = bindings
    routes = top.get("model_route_refs") or {}
    if not isinstance(routes, Mapping) or not all(isinstance(v, str) and v in route_ids for v in routes.values()) \
            or not set(routes) <= labels | _BUILTIN_ROLES:
        _reject("route_unknown", "模型路由只能引用设置页已审的路由")
    out["model_route_refs"] = dict(sorted(routes.items()))
    defaults = _known(top.get("defaults") or {}, frozenset(_DEFAULTS), "默认值")
    clean_defaults: dict[str, Any] = {}
    for key, value in defaults.items():
        rule = _DEFAULTS[key]
        if rule == "date":
            try:
                day = date.fromisoformat(str(value))
            except ValueError:
                _reject("invalid_date", f"{key} 日期写法不对")
            if not date(2000, 1, 1) <= day <= date.today() + timedelta(days=366):
                _reject("out_of_range", f"{key} 日期超出范围")
            clean_defaults[key] = day.isoformat()
        else:
            low, high = rule
            if type(value) is not int or not low <= value <= high:
                _reject("out_of_range", f"{key} 要在 {low}~{high} 之间")
            clean_defaults[key] = value
    out["defaults"] = clean_defaults
    approval = top.get("approval_ref")
    if approval is not None and not (isinstance(approval, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._-]{0,139}", approval)):
        _reject("invalid_ref", "审批待办编号不对")
    out["approval_ref"] = approval
    # 跨公司引用：任何栏里出现本站别家公司的名字都拒收（知识、范围、说明里点名别家都算）。
    others = companies - {settings.erpnext_company}
    flat = json.dumps(out, ensure_ascii=False)
    hit = sorted(name for name in others if name and name in flat)
    if hit:
        _reject("cross_company", f"配置里引用了别家公司：{', '.join(hit)}")
    return out


def diff(before: Mapping[str, Any], after: Mapping[str, Any]) -> list[dict[str, Any]]:
    """逐栏前后对比（给确认卡和 WorkBuddy 起草看）。"""
    rows = []
    for key in sorted(set(before) | set(after)):
        if before.get(key) != after.get(key):
            rows.append({"field": key, "before": before.get(key), "after": after.get(key)})
    return rows


def summary(config: Mapping[str, Any]) -> dict[str, Any]:
    """生效摘要：只给名字和个数，不给工作说明正文（三方合议 4.4：不对外公布便笺正文）。"""
    return {"company": config.get("company"), "industry": config.get("industry"),
            "enabled_features": list(config.get("enabled_features") or []),
            "roles": [{"label": role["label"], "template": role["template"], "tools": len(role["allowed_actions"]),
                       "schedule_ref": role.get("schedule_ref")} for role in config.get("roles") or []],
            "channel_bindings": len(config.get("channel_bindings") or []),
            "defaults": dict(config.get("defaults") or {})}


def _client():
    from .erpnext_client import ErpClient

    return ErpClient.from_settings()


async def read_company_settings() -> dict[str, Any]:
    """现读本公司那份配置：``{config, digest, exists}``；从没存过时 config 为空。"""
    erp = _client()
    try:
        state = await erp.private_note_state(note_key(), NOTE_TITLE)
        rows = await erp.list("Note", fields=["name", "modified"], filters=[["bizhub_source_key", "=", note_key()]], live=True)
    finally:
        await erp.close()
    # version＝便笺最后修改时刻：每存一次就变，回退成同样内容也不同，预演指纹带上它，旧的采用请求不能重放。
    return {"config": state, "digest": digest(state), "exists": bool(state),
            "version": str(rows[0].get("modified") or "") if rows else ""}


async def save_company_settings(config: Mapping[str, Any], *, expected_digest: str) -> dict[str, Any]:
    """按旧内容摘要保存：别人先改了（摘要对不上）就拒收；原生版本冲突时对最新内容重算，同样核摘要。"""
    erp = _client()

    def change(state: dict[str, Any]) -> None:
        if digest(state) != expected_digest:
            raise CompanySettingsError("stale_digest", "配置刚被改过，请按最新内容重新预演")
        state.clear()
        state.update(config)

    try:
        await erp.private_note_state(note_key(), NOTE_TITLE, change)
        saved = await erp.private_note_state(note_key(), NOTE_TITLE)
    finally:
        await erp.close()
    if digest(saved) != digest(config):
        raise CompanySettingsError("not_read_back", "保存后没读回同样的内容")
    return {"config": saved, "digest": digest(saved)}


async def history(limit: int = 10) -> list[dict[str, Any]]:
    """便笺自带的版本记录（track_changes）里取出以前的配置，回退时拿它重新预演、确认、保存。"""
    import base64

    erp = _client()
    try:
        rows = await erp.list("Note", fields=["name"], filters=[["bizhub_source_key", "=", note_key()]], live=True)
        if not rows:
            return []
        versions = await erp.read_method("frappe.client.get_list", doctype="Version",
                                         fields=["name", "creation", "data"],
                                         filters={"ref_doctype": "Note", "docname": rows[0]["name"]},
                                         order_by="creation desc", limit_page_length=max(1, min(limit, 50)))
    finally:
        await erp.close()
    out = []
    for row in versions or []:
        try:
            changed = json.loads(row.get("data") or "{}").get("changed") or []
            old = next(item[1] for item in changed if item and item[0] == "content")
            config = json.loads(base64.b64decode(old, validate=True)) if old else {}
        except (StopIteration, ValueError, TypeError):
            continue
        if isinstance(config, dict):
            out.append({"at": row.get("creation"), "config": config, "digest": digest(config)})
    return out


async def site_context(permitted: Callable[[str], bool]) -> dict[str, Any]:
    """校验要用的本站事实：模板、已启用功能、本站公司、已审路由、本人可用工具。"""
    from backend.architecture.profile_registry import get_runtime_registry
    from backend.modules.platform.agent_runtime.public import agent_model_routing as routing

    registry = get_runtime_registry()
    catalog = registry.resolve_capability("platform.agent_interface.read", "load_bot_catalog")()
    templates = {spec.id: {"tools": tuple(spec.tool_surface), "schedules": (), "name": spec.name_zh}
                 for spec in catalog.list_specs()}
    features = frozenset(str(module.get("module_id") or "") for module in registry.payload.get("modules", [])
                         if module.get("module_id"))
    erp = _client()
    try:
        rows = await erp.read_method_get("frappe.client.get_list", doctype="Company", fields='["name"]',
                                         limit_page_length=50)
    finally:
        await erp.close()
    companies = frozenset(str(row.get("name") or "") for row in rows or [] if isinstance(row, Mapping))
    tools = frozenset(tool for template in templates.values() for tool in template["tools"] if permitted(tool))
    return {"templates": templates, "features": features, "companies": companies,
            "route_ids": frozenset(routing.AGENT_ROUTE_BY_ID), "permitted_tools": tools}


def tool_permitted(claims: Mapping[str, Any]) -> Callable[[str], bool]:
    """岗位工具上限的第三层：本人权限。出确认卡的预演工具只给能办事的人，查账工具人人可用。"""
    granted = set(claims.get("permissions") or ())
    writer = claims.get("read_only") is False and bool(granted & {"*", "messages.review", "operations.write"})
    return lambda tool: writer or not str(tool).startswith("preview_")


async def draft_company_settings(changes: Mapping[str, Any], *, expected_digest: str,
                                 claims: Mapping[str, Any]) -> dict[str, Any]:
    """WorkBuddy 起草：顶层栏整栏替换进当前配置，校验后给差异和站内试读链接；不保存。"""
    import base64

    current = await read_company_settings()
    if expected_digest != current["digest"]:
        return {"status": "rejected", "reason": "stale_digest", "current_digest": current["digest"],
                "hint": "配置刚被改过，请先读最新摘要再起草"}
    proposed = {"schema": SCHEMA, "company": settings.erpnext_company, **current["config"], **dict(changes)}
    try:
        normalized = validate(proposed, **await site_context(tool_permitted(claims)))
    except CompanySettingsError as exc:
        return {"status": "rejected", "reason": exc.code, "hint": exc.message}
    # 链接和回给外部助手的只有它自己起草的那几栏（规范化后）和前后摘要：不把整份私有配置（别的岗位说明、渠道绑定）交出去。
    drafted = {key: normalized[key] for key in changes if key in normalized}
    token = base64.urlsafe_b64encode(json.dumps(drafted, ensure_ascii=False, separators=(",", ":")).encode()).decode()
    link = f"/app/agents?agent=supervisor&settings=draft&base={current['digest']}#draft={token}"
    return {"status": "draft_ready", "changed_fields": [row["field"] for row in diff(current["config"], normalized)],
            "summary_before": summary(current["config"]), "summary_after": summary(normalized), "base_digest": current["digest"],
            "new_digest": digest(normalized), "trial_link": (settings.public_site_url.rstrip("/") + link) if settings.public_site_url else link,
            "note": "草稿没有保存；请管理员打开链接看差异、试读同类旧单，再本人点采用。"}


company_settings_summary_of = summary

__all__ = ["CompanySettingsError", "company_settings_summary_of", "draft_company_settings", "tool_permitted", "SCHEMA", "diff", "digest", "history", "note_key", "read_company_settings",
           "save_company_settings", "site_context", "summary", "validate"]
