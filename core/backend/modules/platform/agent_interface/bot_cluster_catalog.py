"""Declarative enterprise Team catalog, context composition, and WorkBuddy exporter.

通用底座的声明式团队目录加载器（单一正本，同源喂给 Agno Team 与 WorkBuddy 导出器）：
- 岗位由 ``SKILL.md``（AAIF 开放标准）与 ``bot.yaml``（``role_in_team: leader``）声明；
- 强安全防线：实时聊天面 ``allow_write_apply`` 恒为 ``False``，工具白名单仅允许只读查账与安全壳预演；
- 零客户私有词：客户专属规则仅以只读片段动态拼入，绝不写死进通用目录；
- 同源导出 WorkBuddy 插件包（``plugin.json`` + 双 Streamable HTTP ``.mcp.json`` + ``skills/<bot>/SKILL.md``）。
"""

from __future__ import annotations

from dataclasses import dataclass
import io
import json
from pathlib import Path
import re
import tempfile
from typing import Any, Mapping, Sequence
import zipfile

import yaml

DEFAULT_BOTS_DIR = Path(__file__).resolve().parent / "bots"
DEFAULT_SKILLS_DIR = Path(__file__).resolve().parent / "skills"
BOT_SKILL_NAMES: Mapping[str, tuple[str, ...]] = {
    "supervisor": (
        "receivable-reconciliation",
        "payable-procurement-audit",
        "inventory-variance-audit",
        "work-item-triage-and-drafting",
    ),
}
BOT_ID_RE = re.compile(r"^[a-z0-9][a-z0-9-]{0,63}$")
SUPPORTED_TRACKS = frozenset({"fast_api", "acp"})

# 实时聊天面仅开放只读查账工具、隔离只读精确计算器与通用单据安全壳预演工具，严禁静默写账或物理删单工具。
READONLY_ERP_TOOLS = (
    "erp_search_doctypes",
    "erp_get_doctype_schema",
    "erp_list_documents",
    "erp_get_document",
    "erp_count_documents",
    "erp_call_method",
    "erp_search_reports",
    "erp_get_report_meta",
)
ERP_READONLY_SQL_TOOL = "erp_readonly_sql"
READONLY_COMPUTE_TOOL = "readonly_compute"
TRACE_DOCUMENT_CHAIN_TOOL = "trace_document_chain"
OPEN_ERP_VIEW_TOOL = "open_erp_view"
READ_VIEW_DATA_TOOL = "read_view_data"
SHOW_ERP_ATTACHMENTS_TOOL = "show_erp_attachments"
# 只读结果卡（总管提速第一期批 C）：模型按本轮查账结果编号点名，服务端核栏名、出卡；只给声明了卡片能力的网页通道。
SHOW_RESULT_CARDS_TOOL = "show_result_cards"
PREVIEW_EDIT_TOOL = "preview_business_edit_card"
PREVIEW_WORK_ITEM_TOOL = "preview_work_item_action_card"
PREVIEW_THRESHOLD_TOOL = "preview_threshold_impact"
# 总管任务板（三方合议 6.3）：同进程只读，读单员、值班台各报上次成功、积压、阻塞和用量，不起新协议。
READ_TEAM_BOARD_TOOL = "read_team_board"
ALLOWED_REALTIME_BOT_TOOLS = frozenset((
    *READONLY_ERP_TOOLS,
    ERP_READONLY_SQL_TOOL,
    READONLY_COMPUTE_TOOL,
    TRACE_DOCUMENT_CHAIN_TOOL,
    OPEN_ERP_VIEW_TOOL,
    READ_VIEW_DATA_TOOL,
    SHOW_ERP_ATTACHMENTS_TOOL,
    SHOW_RESULT_CARDS_TOOL,
    PREVIEW_EDIT_TOOL,
    PREVIEW_WORK_ITEM_TOOL,
    PREVIEW_THRESHOLD_TOOL,
    READ_TEAM_BOARD_TOOL,
))

_FRONTMATTER_RE = re.compile(r"\A---\s*\n(.*?)\n---\s*\n?(.*)\Z", re.DOTALL)
_DEFAULT_WORKSPACE_URL = "https://<your-bizhub-host>"

# 通用页面与看板口径摘要（100% 通用底座，零客户专词；长尾查账与起草流程已拆入 Agno 按需技能目录）。
GENERIC_PAGE_CALIBER_RULES_ZH = (
    "### 通用页面与看板核数口径\n"
    "- 「关注」＝ `ToDo`（`status = \"Open\"` 且带关注分类/标签，严禁用描述 `like \"%关注%\"`）；"
    "「异常」＝ 阻断或核对不平类未关闭 `ToDo`（`status = \"Open\"`）。\n"
    "- 销售/采购流水与金额以已提交销售单/采购单（`Sales Invoice` / `Purchase Invoice`，`docstatus = 1`）为准；"
    "应收应付以官方账龄汇总报表或未结清单据（`outstanding_amount != 0`）为准；"
    "当前库存以 `Bin`（`actual_qty != 0`）及有效 `Batch`（`batch_qty > 0`）为准。\n"
    "- 核页面数字时按同等筛选条件（`status = \"Open\"` / `docstatus = 1`）并写明口径与截至日；"
    "查概览优先用官方标准报表（`Stock Balance`、`Accounts Receivable Summary`、`Accounts Payable Summary`、`Stock Ledger`）。"
)

_SUPERVISOR_CONFIG_POINTER_ZH = (
    "【官方配置按需查证】问系统设置或官方配置项（如 Selling Settings、Buying Settings、Stock Settings、"
    "Accounts Settings、System Settings、Company）时，先用 erp_get_document 查对应设置表拿本站现值，不背默认值，"
    "无读权照实说未查现值；账号、角色、权限与系统设置均不得由总管或普通确认卡直接修改。"
)
_OFFICIAL_CONFIG_BLOCK_RE = re.compile(
    r"【官方配置只读查证】[\s\S]*?(?=\n<!-- 自动生成段结束 -->|\n<!-- 以下由企业负责人|\n【|\Z)"
)


def slim_site_context_for_supervisor(site_context: str) -> str:
    """日常对话总管每轮默认背景剥离 26 项官方配置表噪音（账本原文完整保留供外部 MCP 与值班台使用）。"""
    raw = str(site_context or "").strip()
    if "【官方配置只读查证】" not in raw:
        return raw
    return _OFFICIAL_CONFIG_BLOCK_RE.sub(_SUPERVISOR_CONFIG_POINTER_ZH, raw, count=1).strip()


class BotCatalogError(ValueError):
    """Raised when a declarative Bot pack violates schema or safety rules."""


@dataclass(frozen=True)
class BotSpec:
    id: str
    name_zh: str
    description_zh: str
    role_in_team: str
    default_track: str
    supported_tracks: tuple[str, ...]
    tool_surface: tuple[str, ...]
    allow_write_apply: bool
    skill_name: str
    skill_description: str
    skill_markdown: str
    skill_body: str
    source_dir: Path
    order: int = 100
    is_default: bool = False

    def public_summary(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "name_zh": self.name_zh,
            "description_zh": self.description_zh,
            "role_in_team": self.role_in_team,
            "default_track": self.default_track,
            "supported_tracks": list(self.supported_tracks),
            "tool_surface": list(self.tool_surface),
            "allow_write_apply": self.allow_write_apply,
            "is_default": self.is_default,
        }


@dataclass(frozen=True)
class BotCatalog:
    bots: Mapping[str, BotSpec]
    default_bot_id: str
    source_root: Path

    def get(self, bot_id: str) -> BotSpec:
        normalized = str(bot_id or "").strip()
        if normalized not in self.bots:
            raise BotCatalogError(f"unknown bot_id: {normalized!r}")
        return self.bots[normalized]

    def leader(self) -> BotSpec:
        return self.bots[self.default_bot_id]

    def list_specs(self) -> list[BotSpec]:
        return list(self.bots.values())

    def catalog_payload(self, *, acp_slot: Mapping[str, Any] | None = None) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "schema_version": "bizhub.bot-catalog.v2",
            "default_bot_id": self.default_bot_id,
            "engine": "agno_team",
            "protocol": "agui",
            "runtime_mode": "agno_team",
            "acp_optional": True,
            "bots": [spec.public_summary() for spec in self.list_specs()],
        }
        if acp_slot is not None:
            payload["acp_slot"] = dict(acp_slot)
        return payload


def _parse_skill_markdown(path: Path) -> tuple[str, str, str, str]:
    raw = path.read_text(encoding="utf-8")
    match = _FRONTMATTER_RE.match(raw)
    if not match:
        raise BotCatalogError(f"{path}: SKILL.md must start with YAML frontmatter")
    meta = yaml.safe_load(match.group(1))
    body = match.group(2).strip()
    if not isinstance(meta, dict):
        raise BotCatalogError(f"{path}: SKILL.md frontmatter must be a mapping")
    name, desc = str(meta.get("name") or "").strip(), str(meta.get("description") or "").strip()
    if not name or not desc or not body:
        raise BotCatalogError(f"{path}: SKILL.md requires non-empty name, description, and body")
    return name, desc, raw, body


def _as_str_tuple(raw: Any, *, field_name: str, source: Path) -> tuple[str, ...]:
    if raw is None:
        return ()
    if not isinstance(raw, list) or any(not isinstance(item, str) or not item.strip() for item in raw):
        raise BotCatalogError(f"{source}: {field_name} must be a list of non-empty strings")
    items = tuple(item.strip() for item in raw)
    if len(items) != len(set(items)):
        raise BotCatalogError(f"{source}: {field_name} must not contain duplicates")
    return items


def _load_one_bot(bot_dir: Path) -> BotSpec:
    yaml_path, skill_path = bot_dir / "bot.yaml", bot_dir / "SKILL.md"
    if not yaml_path.is_file() or not skill_path.is_file():
        raise BotCatalogError(f"{bot_dir}: missing bot.yaml or SKILL.md")
    config = yaml.safe_load(yaml_path.read_text(encoding="utf-8"))
    if not isinstance(config, dict):
        raise BotCatalogError(f"{yaml_path}: bot.yaml must be a YAML mapping")

    bot_id = str(config.get("id") or "").strip()
    if not BOT_ID_RE.fullmatch(bot_id) or bot_id != bot_dir.name:
        raise BotCatalogError(f"{yaml_path}: id {bot_id!r} must match directory {bot_dir.name!r}")
    name_zh, desc_zh = str(config.get("name_zh") or "").strip(), str(config.get("description_zh") or "").strip()
    if not name_zh or not desc_zh:
        raise BotCatalogError(f"{yaml_path}: name_zh and description_zh are required")
    role_in_team = str(config.get("role_in_team") or "").strip()
    if role_in_team != "leader":
        raise BotCatalogError(f"{yaml_path}: role_in_team must be leader")
    # 防线：实时聊天面必须显式声明 allow_write_apply: false，禁止任何静默落账授权。
    if config.get("allow_write_apply") is not False:
        raise BotCatalogError(f"{yaml_path}: allow_write_apply must be explicitly false")

    supported_tracks = _as_str_tuple(config.get("supported_tracks"), field_name="supported_tracks", source=yaml_path)
    default_track = str(config.get("default_track") or "").strip()
    if not supported_tracks or any(t not in SUPPORTED_TRACKS for t in supported_tracks) or default_track not in supported_tracks:
        raise BotCatalogError(f"{yaml_path}: invalid default_track/supported_tracks")

    tool_surface = _as_str_tuple(config.get("tool_surface"), field_name="tool_surface", source=yaml_path)
    disallowed = [tool for tool in tool_surface if tool not in ALLOWED_REALTIME_BOT_TOOLS]
    if not tool_surface or disallowed:
        raise BotCatalogError(f"{yaml_path}: invalid tool_surface {disallowed or 'empty'}")

    skill_name, skill_desc, skill_md, skill_body = _parse_skill_markdown(skill_path)
    if skill_name != bot_id:
        raise BotCatalogError(f"{skill_path}: frontmatter name {skill_name!r} must match {bot_id!r}")
    order_raw = config.get("order", 100)
    if isinstance(order_raw, bool) or not isinstance(order_raw, int):
        raise BotCatalogError(f"{yaml_path}: order must be an integer")

    return BotSpec(
        id=bot_id,
        name_zh=name_zh,
        description_zh=desc_zh,
        role_in_team=role_in_team,
        default_track=default_track,
        supported_tracks=supported_tracks,
        tool_surface=tool_surface,
        allow_write_apply=False,
        skill_name=skill_name,
        skill_description=skill_desc,
        skill_markdown=skill_md,
        skill_body=skill_body,
        source_dir=bot_dir,
        order=order_raw,
        is_default=bool(config.get("is_default", False)),
    )


def load_bot_catalog(bots_dir: Path | None = None) -> BotCatalog:
    """Load and validate all declarative Team packs from ``bots_dir``."""
    root = (bots_dir or DEFAULT_BOTS_DIR).resolve()
    if not root.is_dir():
        raise BotCatalogError(f"bots directory does not exist: {root}")
    loaded = [
        _load_one_bot(entry)
        for entry in sorted(root.iterdir())
        if entry.is_dir() and not entry.name.startswith((".", "_"))
    ]
    if not loaded:
        raise BotCatalogError(f"no bot packs found in {root}")
    loaded.sort(key=lambda item: (item.order, item.id))
    leaders = [item.id for item in loaded if item.role_in_team == "leader"]
    defaults = [item.id for item in loaded if item.is_default]
    if len(leaders) != 1 or defaults != leaders:
        raise BotCatalogError(f"exactly one leader/default bot is required (leaders={leaders}, defaults={defaults})")
    return BotCatalog(bots={item.id: item for item in loaded}, default_bot_id=leaders[0], source_root=root)


def skill_summaries() -> list[dict[str, str]]:
    """每个岗位的手册和它按需加载的技能手册（SKILL.md）：名字和一句说明，照岗位实际加载的那几本（规则地图读）。"""

    catalog = load_bot_catalog()
    rows: list[dict[str, str]] = []
    for spec in catalog.list_specs():
        rows.append({"kind": "bot", "name": spec.id, "name_zh": spec.name_zh, "description": spec.skill_description})
        wanted = BOT_SKILL_NAMES.get(spec.id)
        paths = ([DEFAULT_SKILLS_DIR / name / "SKILL.md" for name in wanted] if wanted
                 else sorted(DEFAULT_SKILLS_DIR.glob("*/SKILL.md")))
        for path in paths:
            if path.is_file():
                name, description, _raw, _body = _parse_skill_markdown(path)
                rows.append({"kind": "skill", "name": name, "name_zh": "", "description": description})
    return rows


def compose_bot_instructions(
    spec: BotSpec,
    *,
    site_context: str = "",
    enterprise_rules: Sequence[str] = (),
) -> str:
    """Assemble instructions from the generic SKILL.md plus dynamic read-only context."""
    sections = [f"# 岗位角色：{spec.name_zh}（{spec.id}）", spec.skill_body.strip()]
    cleaned_site = (
        slim_site_context_for_supervisor(site_context)
        if spec.id == "supervisor"
        else str(site_context or "").strip()
    )
    if cleaned_site:
        sections.append("## 当前站点只读数据地图（来自 ERPNext System Settings.agent_instructions）\n" + cleaned_site)
    if cleaned_rules := [str(item or "").strip() for item in enterprise_rules if str(item or "").strip()]:
        sections.append("## 当前企业只读业务规则补充\n" + "\n\n".join(cleaned_rules))
    return "\n\n".join(sections).strip()


def _discover_enterprise_query_rules() -> list[str]:
    """零私有硬编码动态发现已注册企业的只读业务规则与可选厂规 Markdown（通用空站自动为空）。"""
    discovered: list[str] = []
    try:
        from backend.modules.platform.agent_runtime.public import installed_agent_host

        policy = installed_agent_host().contracts.query_policies.get("supervisor-agent")
    except Exception:
        return discovered
    if policy is None:
        return discovered

    director = getattr(policy, "director", None)
    business_rules_fn = getattr(director, "business_rules", None) if director is not None else None
    if callable(business_rules_fn):
        try:
            text = str(business_rules_fn() or "").strip()
            if text:
                discovered.append(text)
        except Exception:
            pass

    for owner in (director, policy):
        if owner is None:
            continue
        for attr in ("enterprise_rule_markdown_paths", "enterprise_rule_paths"):
            raw_paths = getattr(owner, attr, None)
            if not raw_paths:
                continue
            for raw_path in raw_paths:
                try:
                    path = Path(raw_path)
                    if path.is_file():
                        text = path.read_text(encoding="utf-8").strip()
                        if text:
                            discovered.append(text)
                except Exception:
                    continue
    return discovered


async def load_site_readonly_context(
    *,
    role: str = "director",
    enterprise_rule_paths: Sequence[str | Path] = (),
) -> tuple[str, tuple[str, ...]]:
    """Load ERPNext System Settings.agent_instructions, dynamic enterprise rules, and generic page caliber."""
    try:
        from backend.modules.platform.agent_runtime.public import erpnext_site_instructions

        site_text = str(await erpnext_site_instructions(role) or "").strip()
    except Exception:
        site_text = ""

    rules: list[str] = []
    # 第一槽：企业私有契约自动发现（通用空站下自动为空）。
    rules.extend(_discover_enterprise_query_rules())
    # 显式传入的可选 Markdown 厂规文件。
    for raw_path in enterprise_rule_paths:
        path = Path(raw_path)
        if path.is_file() and (text := path.read_text(encoding="utf-8").strip()):
            rules.append(text)
    # 第二槽：通用页面与看板口径摘要（100% 通用底座，零客户词）。
    rules.append(GENERIC_PAGE_CALIBER_RULES_ZH)
    deduped = tuple(dict.fromkeys(item for item in rules if item))
    return site_text, deduped


def export_workbuddy_plugin_bundle(
    target_dir: str | Path,
    *,
    workspace_url: str = _DEFAULT_WORKSPACE_URL,
    plugin_name: str = "bizhub-enterprise-bots",
    plugin_version: str = "1.0.0",
    bots_dir: Path | None = None,
) -> dict[str, Any]:
    """Export a WorkBuddy-compatible plugin directory from the same SKILL.md sources."""
    if (bots_dir is not None or plugin_name != "bizhub-enterprise-bots"
            or not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", plugin_version)
            or workspace_url != _DEFAULT_WORKSPACE_URL):
        raise BotCatalogError("公开包只允许通用模板，不接收自定义目录、站点和可执行内容")
    catalog = load_bot_catalog()
    dest = Path(target_dir).resolve()
    if dest.exists() and any(dest.iterdir()):
        raise BotCatalogError("通用包必须导出到空目录")
    skills_dir = dest / "skills"
    skills_dir.mkdir(parents=True, exist_ok=True)
    plugin_dir = dest / ".claude-plugin"
    plugin_dir.mkdir(parents=True, exist_ok=True)
    base_url = str(workspace_url or _DEFAULT_WORKSPACE_URL).strip().rstrip("/") or _DEFAULT_WORKSPACE_URL

    exported_skills: list[dict[str, Any]] = []
    # 公开包只发布登记过的通用技能名和固定只读说明。运行时手册、站点举例及厂规不出站。
    for bot_id, names in BOT_SKILL_NAMES.items():
        catalog.get(bot_id)
        for name in (bot_id, *names):
            if not BOT_ID_RE.fullmatch(name):
                raise BotCatalogError("技能名未通过审核")
            relative = f"skills/{name}/SKILL.md"
            target = dest / relative
            target.parent.mkdir(parents=True, exist_ok=True)
            description = "用本人的只读权限核对正式报表，无法确认的资料请在站内核实。"
            target.write_text(f"---\nname: {name}\ndescription: {description}\n---\n\n"
                              "仅查询获准公司和单据。禁止代为执行、修改设置、转发附件或改变收款账户。\n",
                              encoding="utf-8")
            exported_skills.append({"id": name, "name": name, "description": description,
                                    "path": relative, "allow_write_apply": False})

    mcp_config = {
        "mcpServers": {
            "bizhub-readonly": {
                "type": "streamable-http",
                "url": f"{base_url}/api/v2/mcp",
                "headers": {
                    "Authorization": "token ${BIZHUB_READONLY_MCP_TOKEN}",
                    "Accept": "application/json, text/event-stream",
                },
                "description": "BizHub BOS ERPNext 只读查账 MCP 入口（仅使用只读账号令牌）",
            },
            "bizhub-bots": {
                "type": "streamable-http",
                "url": f"{base_url}/api/bots/mcp",
                "headers": {
                    "Authorization": "token ${BIZHUB_READONLY_MCP_TOKEN}",
                    "Accept": "application/json, text/event-stream",
                },
                "description": "BizHub BOS 单据串查、预演确认卡与本公司配置诊断入口（查单查报表用 bizhub-readonly）",
            },
        }
    }
    mcp_path = dest / ".mcp.json"
    mcp_path.write_text(json.dumps(mcp_config, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")

    plugin_manifest = {
        "schema_version": "workbuddy.plugin.v1",
        "name": plugin_name,
        "version": plugin_version,
        "display_name": "BizHub BOS 通用企业岗位数字员工包",
        "description": "总管按需查阅应收、采购应付、库存和待办手册，通过统一的只读接口查账。",
        "default_skill": catalog.default_bot_id,
        "mcp_config": ".mcp.json",
        "skills": exported_skills,
        "safety_policy": {
            "allow_silent_write_apply": False,
            "draft_physical_delete_forbidden": True,
            "confirm_before_write_dialog_required": True,
            "support_bundle_dynamic_redaction_required": True,
        },
    }
    plugin_path = plugin_dir / "plugin.json"
    plugin_path.write_text(json.dumps(plugin_manifest, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {
        "target_dir": str(dest),
        "plugin_json": str(plugin_path),
        "mcp_json": str(mcp_path),
        "skills": [entry["path"] for entry in exported_skills],
        "bot_count": len(exported_skills),
        "mcp_servers": sorted(mcp_config["mcpServers"].keys()),
    }


def export_workbuddy_plugin_zip_bytes(
    *,
    workspace_url: str = _DEFAULT_WORKSPACE_URL,
    plugin_name: str = "bizhub-enterprise-bots",
    plugin_version: str = "1.0.0",
    bots_dir: Path | None = None,
) -> bytes:
    """复用 ``export_workbuddy_plugin_bundle`` 在内存中打成通用 WorkBuddy 插件 zip（100% 无密钥）。"""
    with tempfile.TemporaryDirectory(prefix="bizhub-workbuddy-") as tmp:
        root = Path(tmp)
        export_workbuddy_plugin_bundle(
            root,
            workspace_url=workspace_url,
            plugin_name=plugin_name,
            plugin_version=plugin_version,
            bots_dir=bots_dir,
        )
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, mode="w", compression=zipfile.ZIP_DEFLATED) as archive:
            for file_path in sorted(p for p in root.rglob("*") if p.is_file()):
                rel = file_path.relative_to(root).as_posix()
                info = zipfile.ZipInfo(rel, date_time=(2026, 1, 1, 0, 0, 0))
                info.compress_type = zipfile.ZIP_DEFLATED
                archive.writestr(info, file_path.read_bytes())
        return buf.getvalue()
