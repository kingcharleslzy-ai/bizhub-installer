from __future__ import annotations

import asyncio
import json
import os
import re
import subprocess
import sys
from copy import deepcopy
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from typing import Any, Literal
from urllib.parse import parse_qs, urlparse
from uuid import UUID, uuid4
from zoneinfo import ZoneInfo

from backend.kernel.runtime.public import repository_root, site_config_value
from backend.architecture.profile_registry import get_runtime_registry
from backend.architecture.runtime_startup import declare_runtime_from_settings
from backend.kernel.rule_governance.public import plan_rule_change
from .business_fact_query_service import (
    BusinessFactQueryError,
    list_queryable_facts,
    run_fact_query,
)
from .live_tool_relay import (
    TOOL_SCHEMA_VERSION,
    TOOL_CALL_ID,
    MAX_TEXT_CHARS,
    BizhubMcpError,
    _redact_text,
    _truncate,
    live_read_target,
    relay_tencent_tool,
)
from .mcp_capabilities import mcp_interface_slots
from .tool_access import record_call, tool_access
from backend.modules.platform.agent_runtime.public import (
    get_business_write_owner,
    list_business_write_owners,
    summarize_business_write_ownership,
)
from backend.kernel.rule_governance.public import ModuleManifestError, reset_module_manifest_source_index_cache
from backend.modules.platform.agent_runtime.public import (
    build_system_map,
    check_module_manifest_drift,
    explain_module_metric,
    get_module_evidence,
    get_module_manifest,
    list_module_anomalies,
    list_module_manifests,
)
from backend.modules.platform.agent_runtime.public import (
    label_list_by_kind,
    preview_module_action,
)
from backend.modules.platform.evidence.public import (
    canonical_contract_paths,
    historical_evidence_paths,
)


async def refresh_wechat_presentations_for_sources_safely(
    *args: Any, **kwargs: Any
) -> bool:
    from backend.modules.platform.source_ingress.public import (
        refresh_wechat_presentations_for_sources_safely as refresh,
    )

    return await refresh(*args, **kwargs)


RESOURCE_SCHEMA_VERSION = "bizhub-mcp-resources.p1"
PROMPT_SCHEMA_VERSION = "bizhub-mcp-prompts.p1"


def _live_paths() -> dict[str, Any]:
    """Where this deployment's live backend is, for context; unset reads as not configured."""

    try:
        host, root = live_read_target()
    except BizhubMcpError as exc:
        return {"configured": False, "message": exc.message}
    return {
        "site": site_config_value("public_site_url"),
        "ssh": f"ssh {host}",
        "backend": root,
        "repo": f"{root}/repo",
    }


DEFAULT_PROFILE = "local-dev"
VALID_PROFILES = {"local-dev", "live-readonly", "production-agent", "operator"}
VALID_SURFACES = ("dev", "data", "duty-desk", "all")
DEFAULT_SURFACE = "all"
# One implementation, two surfaces. ``dev`` is repository-bound: every tool in
# it answers from the checkout (docs, manifests, registries, source) and needs
# no deployment or database. ``data`` is deployment-bound: live host, live
# SQLite, Resident AI records, company-agent runners and script execution, all
# still behind the existing profile/owner gates. Tools in both are the declared
# dual-surface tools; they must degrade their deployment-only fields on ``dev``
# instead of reaching for a database. Which surfaces and profiles expose a tool,
# and whether it writes, is declared by its module (``surfaces.mcp_tools[]``:
# ``agent_surfaces``, ``live_readonly``, ``read_only``), not listed here.
# The duty desk (skills/bizhub-review-autopilot) is an unattended single-case
# worker. Its surface is not listed here: each module marks the tools the desk may
# call with ``surfaces.mcp_tools[].duty_desk`` in its own manifest, so a newly
# registered gateway reaches the desk without editing this file.
DEV_SURFACE_UNAVAILABLE = "unavailable_on_dev_surface"
MCP_SERVER_BASE_INSTRUCTIONS = (
    "BizHub MCP: use the smallest relevant read-only evidence tool before conclusions. Direct business SQL writes "
    "are forbidden; business facts can only be "
    "delegated to existing backend gate/review/apply owners. Never return secrets or protected media inline. "
    "Current business records live in ERPNext: read them with the separate erpnext MCP server (Frappe's own "
    "read tools) under a read-only account. The old SQLite database is a frozen archive; never download or "
    "clone it."
)
LIVE_READONLY_MAX_TEXT_CHARS = 4_000
LIVE_READONLY_MAX_SEARCH_RESULTS = 8
MAX_SEARCH_LIMIT = 50
MAX_SCRIPT_LIST_LIMIT = 500

SCRIPT_MUTATION_POLICIES = {"live_write_possible", "ops_mutation"}
SCRIPT_DISABLED_STATUSES = {"disabled_or_legacy", "retired"}
# Generic MCP script execution is limited to read-only scripts and module-owned
# decision-pack drivers, which write only through their Owner's
# preview -> apply -> readback. Every other script is refused (fail-closed).
DECISION_PACK_SCRIPT_RE = re.compile(r"apply_[a-z0-9_]+_decision_pack\.py")


def _script_mcp_executable(item: dict[str, Any]) -> bool:
    if str(item.get("policy") or "") == "read_only":
        return True
    return bool(DECISION_PACK_SCRIPT_RE.fullmatch(str(item.get("name") or ""))) and bool(
        str(item.get("module_id") or "").strip()
    )


@dataclass(frozen=True)
class BizhubMcpTool:
    name: str
    namespace: str
    title: str
    description: str
    input_schema: dict[str, Any]
    canonical_owner: str
    migration_status: str = "active"
    read_only: bool = True
    destructive: bool = False
    idempotent: bool = True
    open_world: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "namespace": self.namespace,
            "title": self.title,
            "description": self.description,
            "input_schema": self.input_schema,
            "read_only": self.read_only,
            "destructive": self.destructive,
            "idempotent": self.idempotent,
            "open_world": self.open_world,
            "canonical_owner": self.canonical_owner,
            "migration_status": self.migration_status,
        }


@dataclass(frozen=True)
class BizhubMcpResource:
    uri: str
    title: str
    description: str
    mime_type: str = "text/markdown"

    def to_dict(self) -> dict[str, str]:
        return {
            "uri": self.uri,
            "title": self.title,
            "description": self.description,
            "mime_type": self.mime_type,
        }


@dataclass(frozen=True)
class _RegisteredScriptPlan:
    """Resolved registry-declared script invocation shared by plan and run."""

    item: dict[str, Any]
    policy: str
    action_name: str
    action_registry: Any
    is_mutating: bool
    command: list[str]
    display_command: list[str]
    timeout_seconds: int


@dataclass(frozen=True)
class BizhubMcpPrompt:
    name: str
    title: str
    description: str
    template: str

    def to_dict(self) -> dict[str, str]:
        return {
            "name": self.name,
            "title": self.title,
            "description": self.description,
        }


def default_repo_root() -> Path:
    # Repository anchor: this module moved from ``backend/services`` into
    # ``backend/modules/platform/agent_interface``; ``parents[2]`` from here is
    # ``backend/modules``, not the repository root (see #452/#456).
    return repository_root()


def _extract_markdown_section(text: str, heading: str) -> str:
    lines = text.splitlines()
    start: int | None = None
    heading_level: int | None = None
    for index, line in enumerate(lines):
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", line)
        if not match:
            continue
        if match.group(2).strip() == heading:
            start = index
            heading_level = len(match.group(1))
            break
    if start is None or heading_level is None:
        return ""
    end = len(lines)
    for index in range(start + 1, len(lines)):
        match = re.match(r"^(#{1,6})\s+(.+?)\s*$", lines[index])
        if match and len(match.group(1)) <= heading_level:
            end = index
            break
    return "\n".join(lines[start:end]).strip()


def _build_release_flow(repo_root: Path) -> dict[str, Any]:
    rules_path = repo_root / "CURRENT_RULES.md"
    section_text = ""
    if rules_path.exists():
        section_text = _extract_markdown_section(rules_path.read_text(encoding="utf-8"), "6. 提交和发布")
    commands = sorted(set(re.findall(r"`([^`]*(?:guardrails|deploy_tencent_live_backend|health)[^`]*)`", section_text)))
    return {
        "source_of_truth": "CURRENT_RULES.md#提交和发布",
        "source_path": str(rules_path),
        "source_found": bool(section_text),
        "section_text": section_text,
        "commands": commands,
        "update_rule": "流程变动时更新承载该事实的唯一权威；README、CHANGELOG、current-contracts 和脑图只在各自入口、历史、可复用合同或模块关系实际变化时更新。MCP 启动上下文会动态读取 CURRENT_RULES.md 的“提交和发布”段。",
    }


def _json_schema(properties: dict[str, Any], *, required: list[str] | None = None) -> dict[str, Any]:
    return {
        "type": "object",
        "properties": properties,
        "required": required or [],
        "additionalProperties": False,
    }


def _provider_module_owner(provider: Any, attribute: str) -> str:
    """Derive the canonical owner from the providing module's manifest.

    The customer-facing tools resolve their owner through the MCP interface
    slot providers: the slot function's defining module is matched against
    each module manifest's package, and the manifest-declared module id names
    the owner.  An absent provider (subset Profile) falls back to a neutral
    placeholder instead of hard-coding any deployment path.
    """

    function = getattr(provider, attribute, None)
    module_name = str(getattr(function, "__module__", "") or "")
    for manifest in list_module_manifests():
        package = str((manifest.get("architecture") or {}).get("target_package") or "")
        if package and module_name.startswith(package + "."):
            return f"module manifest owner:{manifest.get('module_id')}"
    return "mcp interface slot provider (module manifest owner unresolved)"


# A tool payload may carry images under this key; the stdio MCP server turns them
# into standard MCP image content instead of text (agent_view_source_images only).
MCP_IMAGE_CONTENT_KEY = "_mcp_image_content"


def separate_source_images(batch: dict[str, Any]) -> list[dict[str, Any]]:
    """原图与文字分离，两种传输共用消息内的编号和图注。"""
    images: list[dict[str, Any]] = []
    for message in batch["messages"]:
        refs = []
        for position, image in enumerate(message.pop("images")):
            label = f"图{len(images) + 1}：消息 {message['message_id']} 第{position + 1}张 {message['time'] or ''}"
            images.append({"label": label, "mime_type": image["mime_type"], "data": image["data"]})
            refs.append(f"图{len(images)}")
        message["image_refs"] = refs
    return images


SURFACE_INSTRUCTIONS = {
    "dev": (
        " Surface=dev: repository-bound tools only (contracts, manifests, registries, placement, script plans). "
        "It has no database and no deployment access; deployment-only fields degrade to "
        f"\"{DEV_SURFACE_UNAVAILABLE}\". Switch to the data surface for live facts."
    ),
    "data": (
        " Surface=data: deployment-bound tools only (live health, registered business facts, owner previews, "
        "Resident AI records, company-agent delegation, registered script execution). Repository placement and "
        "contract questions belong on the dev surface."
    ),
    "duty-desk": (
        " Surface=duty-desk: the bounded unattended duty-desk set. Read registered case facts with "
        "platform_query_fact; read any other current record with the separate erpnext MCP server's "
        "read tools (list_documents, get_document, count_documents). The formal answer, correction and recheck "
        "gateways plus bounded repair-research tools are exposed; nothing else is. A missing tool "
        "means the question is out of this desk's scope, not that it should be answered with ad-hoc SQL."
    ),
    "all": "",
}


def _peer_surface_pointer(surface: str) -> dict[str, Any]:
    peer = {"dev": "data", "data": "dev"}.get(surface)
    if surface == "duty-desk":
        note = (
            "surface=duty-desk is a bounded subset of surface=all for the unattended duty desk; "
            "it has no peer surface. Current records are read from ERPNext through the erpnext MCP server."
        )
    elif peer:
        note = (
            "One implementation, two surfaces: dev is repository-bound, data is deployment-bound. "
            "Ask the peer surface instead of guessing when a question needs the other side."
        )
    else:
        note = "surface=all exposes both surfaces from one server; no peer surface is needed."
    return {
        "current_surface": surface,
        "peer_surface": peer,
        "peer_mcp_server": f"bizhub-{peer}" if peer else None,
        "peer_entry_argument": f"--surface {peer}" if peer else None,
        "note": note,
    }


def build_mcp_server_instructions(profile: str, surface: str = DEFAULT_SURFACE) -> str:
    profile_note = (
        " This server is running live-readonly: explain, search, inspect, preview, and plan only; mutating and "
        "publish/execute tools are not exposed."
        if profile == "live-readonly"
        else " This profile may expose execute/publish delegation tools, but they still require explicit allow flags, "
        "existing owner gates, audit logs, and formal readback."
    )
    return MCP_SERVER_BASE_INSTRUCTIONS + profile_note + SURFACE_INSTRUCTIONS.get(surface, "")


def _read_text(path: Path, *, limit: int = MAX_TEXT_CHARS) -> str:
    return _truncate(path.read_text(encoding="utf-8"), limit)


def _relative_path(path: Path, root: Path) -> str:
    try:
        return path.resolve().relative_to(root.resolve()).as_posix()
    except ValueError:
        return path.as_posix()


def _safe_doc_path(repo_root: Path, relative: str) -> Path:
    candidate = (repo_root / relative).resolve()
    root = repo_root.resolve()
    if root not in (candidate, *candidate.parents):
        raise BizhubMcpError("path_outside_repo", f"path is outside repository: {relative}")
    if not candidate.exists() or not candidate.is_file():
        raise BizhubMcpError("document_not_found", f"document not found: {relative}")
    return candidate


def _load_json(path: Path) -> dict[str, Any]:
    try:
        return json.loads(path.read_text(encoding="utf-8"))
    except FileNotFoundError as exc:
        raise BizhubMcpError("file_not_found", f"file not found: {_relative_path(path, path.parents[1])}") from exc
    except json.JSONDecodeError as exc:
        raise BizhubMcpError("invalid_json", f"invalid JSON in {path.name}: {exc}") from exc


def _search_text_files(files: list[Path], *, repo_root: Path, query: str, limit: int) -> list[dict[str, Any]]:
    needle = query.strip().lower()
    if not needle:
        raise BizhubMcpError("missing_query", "query is required")
    limit = max(1, min(int(limit or 10), MAX_SEARCH_LIMIT))
    rows: list[dict[str, Any]] = []
    for path in files:
        try:
            text = path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        for line_number, line in enumerate(text.splitlines(), start=1):
            if needle in line.lower():
                rows.append(
                    {
                        "path": _relative_path(path, repo_root),
                        "line": line_number,
                        "excerpt": line.strip()[:500],
                    }
                )
                if len(rows) >= limit:
                    return rows
    return rows


def _contract_files(repo_root: Path) -> list[Path]:
    return canonical_contract_paths(repo_root)


def _history_files(repo_root: Path) -> list[Path]:
    return historical_evidence_paths(repo_root)


def _load_script_registry(repo_root: Path) -> list[dict[str, Any]]:
    payload = _load_json(repo_root / "scripts" / "registry" / "scripts.json")
    scripts = payload.get("scripts", [])
    if not isinstance(scripts, list):
        raise BizhubMcpError("invalid_script_registry", "scripts registry does not contain a scripts list")
    return [item for item in scripts if isinstance(item, dict)]


def _find_registered_script(repo_root: Path, script: str) -> dict[str, Any]:
    needle = script.strip()
    if not needle:
        raise BizhubMcpError("missing_script", "script is required")
    for item in _load_script_registry(repo_root):
        names = {
            str(item.get("name") or ""),
            str(item.get("tool_alias") or ""),
            str(item.get("replacement") or ""),
        }
        if needle in names:
            return item
    raise BizhubMcpError("script_not_registered", f"script is not registered: {script}")


def _registered_script_path(repo_root: Path, item: dict[str, Any]) -> Path:
    name = str(item.get("name") or "").strip()
    if not name:
        raise BizhubMcpError("invalid_script_registry", "registered script is missing name")
    replacement = str(item.get("replacement") or "").strip()
    target_dir = str(item.get("target_dir") or "scripts/").strip() or "scripts/"
    candidates = []
    if replacement:
        candidates.append(repo_root / replacement)
    candidates.append(repo_root / target_dir / name)
    candidates.append(repo_root / "scripts" / name)
    root = repo_root.resolve()
    for candidate in candidates:
        resolved = candidate.resolve()
        if root not in (resolved, *resolved.parents):
            continue
        if resolved.exists() and resolved.is_file():
            return resolved
    raise BizhubMcpError("registered_script_missing", f"registered script file not found: {name}")


def _registered_script_command(repo_root: Path, item: dict[str, Any]) -> list[str]:
    path = _registered_script_path(repo_root, item)
    suffix = path.suffix.lower()
    if suffix == ".py":
        try:
            module_parts = path.relative_to(repo_root.resolve()).with_suffix("").parts
        except ValueError:
            module_parts = ()
        if module_parts and all(part.isidentifier() for part in module_parts):
            return [sys.executable, "-m", ".".join(module_parts)]
        return [sys.executable, str(path)]
    if suffix == ".sh":
        return ["bash", str(path)]
    if suffix == ".ps1":
        return ["pwsh", "-NoLogo", "-NoProfile", "-File", str(path)]
    raise BizhubMcpError("unsupported_registered_script_type", f"unsupported script type: {path.name}")


def _score_script(query_terms: list[str], item: dict[str, Any]) -> int:
    haystack = " ".join(
        str(item.get(key) or "")
        for key in ("name", "category", "policy", "reason", "owner", "migration", "target_dir", "replacement", "status")
    ).lower()
    score = 0
    for term in query_terms:
        if term and term in haystack:
            score += 1
        if term and str(item.get("name") or "").lower().startswith(term):
            score += 2
    return score


def _script_registry_row(item: dict[str, Any]) -> dict[str, Any]:
    policy = str(item.get("policy") or "")
    return {
        "name": item.get("name"),
        "tool_alias": item.get("tool_alias"),
        "category": item.get("category"),
        "policy": policy,
        "owner": item.get("owner"),
        "migration": item.get("migration"),
        "status": item.get("status"),
        "deprecated": item.get("deprecated", False),
        "replacement": item.get("replacement"),
        "reason": item.get("reason"),
        "risk": "live_or_ops_risk" if policy in {"live_write_possible", "ops_mutation"} else policy,
        "mcp_execution_tool": "ops_run_registered_script",
    }


def _script_registry_summary(items: list[dict[str, Any]]) -> dict[str, Any]:
    by_policy: dict[str, int] = {}
    by_category: dict[str, int] = {}
    deprecated_count = 0
    for item in items:
        policy = str(item.get("policy") or "unknown")
        category = str(item.get("category") or "unknown")
        by_policy[policy] = by_policy.get(policy, 0) + 1
        by_category[category] = by_category.get(category, 0) + 1
        if item.get("deprecated", False):
            deprecated_count += 1
    return {
        "schema_version": TOOL_SCHEMA_VERSION,
        "source": "scripts/registry/scripts.json",
        "total_registered": len(items),
        "deprecated_count": deprecated_count,
        "active_count": len(items) - deprecated_count,
        "by_policy": dict(sorted(by_policy.items())),
        "by_category": dict(sorted(by_category.items())),
        "mcp_surface": [
            "ops_list_registered_scripts",
            "ops_find_related_scripts",
            "ops_get_registered_script",
            "ops_run_registered_script",
        ],
        "one_tool_per_script": False,
        "dynamic_registry_tooling": True,
    }


def _json_ready(value: Any) -> Any:
    return json.loads(json.dumps(value, ensure_ascii=False, default=str))


def _fact_query_error_message(error: BusinessFactQueryError) -> str:
    """Keep the registry's own repair hints (params + examples) in the message.

    ``BizhubMcpError`` carries only a code and a message, so a caller that got
    a fact_id or a parameter wrong must be able to fix it from the message
    alone instead of making a second discovery call.
    """

    parts = [error.message]
    detail = error.detail
    for label, key in (
        ("required_params", "required_params"),
        ("allowed_params", "allowed_params"),
        ("example_params", "example_params"),
        ("known_fact_ids", "known_fact_ids"),
        ("example_questions", "example_questions"),
    ):
        value = detail.get(key)
        if not value:
            continue
        rendered = json.dumps(value, ensure_ascii=False, default=str)
        parts.append(f"{label}={rendered}")
    return " | ".join(parts)


def _dict_value(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _first_dict(*values: Any) -> dict[str, Any]:
    for value in values:
        if isinstance(value, dict) and value:
            return value
    return {}


def _first_list(*values: Any) -> list[Any]:
    for value in values:
        if isinstance(value, list) and value:
            return value
    return []


def _tool_plan(name: str, purpose: str, *, arguments: dict[str, Any] | None = None) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "tool": name,
        "purpose": purpose,
        "read_only": True,
    }
    if arguments:
        payload["suggested_arguments"] = arguments
    return payload


def _autonomous_readonly_policy() -> dict[str, Any]:
    return {
        "schema_version": "bizhub.autonomous_readonly_policy.v1",
        "allowed": True,
        "default_mode": "evidence_first_readonly_investigation",
        "temporary_diagnosis_allowed": True,
        "business_fact_write_enabled": False,
        "direct_mcp_sql_writer_enabled": False,
        "allowed_evidence_sources": [
            "current_contracts",
            "current_code_search",
            "formal_api_readback",
            "erpnext_readonly_read",
            "runtime_health_or_deploy_marker",
            "registered_readonly_script",
            "scratch_or_tmp_readonly_artifact",
        ],
        "temporary_script_policy": {
            "default": "prefer_existing_mcp_or_registered_tool",
            "allowed_when": [
                "no_existing_mcp_tool_or_registered_script_covers_the_question",
                "readonly_bounded_no_secrets_no_production_mutation",
                "output_stays_in_scratch_or_tmp_and_is_not_a_contract",
            ],
            "promote_when_reused": [
                "mcp_tool_or_resource",
                "script_registry_entry",
                "current_contract",
                "module_manifest_or_existing_owner_gate",
            ],
        },
        "formalization_required_for": [
            "closing_resident_ai_observation",
            "writing_business_fact",
            "changing_metric_or_anomaly_definition",
            "making_a_repeatable_client_or_agent_capability",
        ],
        "recommended_supporting_tools": [
            _tool_plan("docs_search_contracts", "先查 current-contracts 是否已有口径或 owner。"),
            _tool_plan("platform_get_system_map", "跨模块定位 route/API/service/table/writer/evidence/action guidance。"),
            _tool_plan("ops_find_related_scripts", "需要脚本时先找 registry 里已有只读脚本，不默认新写临时脚本。"),
            _tool_plan("erpnext.list_documents", "当前单据和账用 ERPNext 官方查账工具只读查；禁止写。"),
        ],
        "not_allowed": [
            "raw_business_sql_write",
            "routine_full_tencent_live_sqlite_download_or_clone",
            "unregistered_production_mutation_script",
            "turning_temporary_diagnosis_into_formal_fact",
            "committing_secrets_or_raw_protected_media",
            "bypassing_existing_backend_gate_or_review_apply",
        ],
    }


class BizhubMcpService:
    """BizHub MCP production-agent adapter.

    This is the canonical internal tool layer. A real MCP SDK server, Codex App
    plugin, or future Agents SDK runner should wrap this service instead of
    re-implementing BizHub business lookups or Resident AI record publishing.
    """

    def __init__(
        self,
        *,
        repo_root: Path | None = None,
        profile: str = DEFAULT_PROFILE,
        surface: Literal["dev", "data", "duty-desk", "all"] = DEFAULT_SURFACE,
        resident_ai_session_factory: Any | None = None,
    ):
        self.repo_root = (repo_root or default_repo_root()).resolve()
        if profile not in VALID_PROFILES:
            raise BizhubMcpError("invalid_profile", f"profile must be one of {sorted(VALID_PROFILES)}")
        if surface not in VALID_SURFACES:
            raise BizhubMcpError("invalid_surface", f"surface must be one of {sorted(VALID_SURFACES)}")
        self.profile = profile
        self.surface = surface
        self.max_text_chars = LIVE_READONLY_MAX_TEXT_CHARS if profile == "live-readonly" else MAX_TEXT_CHARS
        self.max_search_results = LIVE_READONLY_MAX_SEARCH_RESULTS if profile == "live-readonly" else MAX_SEARCH_LIMIT
        self._resident_ai_session_factory = resident_ai_session_factory
        self._runtime_registry = declare_runtime_from_settings()
        runtime_tools = self._runtime_registry.resolve_mcp_tools(self._build_tools())
        runtime_tools.update(self._build_governance_tools())
        self._tools = self._filter_tools_for_surface(self._filter_tools_for_profile(runtime_tools))
        self._resources = self._build_resources()
        self._prompts = self._build_prompts()

    def _filter_tools_for_profile(self, tools: dict[str, BizhubMcpTool]) -> dict[str, BizhubMcpTool]:
        if self.profile != "live-readonly":
            return tools
        declared = self._runtime_registry.mcp_tool_declarations()
        return {
            name: tool
            for name, tool in tools.items()
            if declared.get(name, {}).get("live_readonly") and declared[name].get("read_only") and tool.read_only
        }

    def _filter_tools_for_surface(self, tools: dict[str, BizhubMcpTool]) -> dict[str, BizhubMcpTool]:
        if self.surface == "all":
            return tools
        if self.surface == "duty-desk":
            allowed = set(self._runtime_registry.duty_desk_tools())
        else:
            allowed = {
                name for name, declared in self._runtime_registry.mcp_tool_declarations().items()
                if self.surface in (declared.get("agent_surfaces") or [])
            }
        return {name: tool for name, tool in tools.items() if name in allowed}

    def list_tools(self) -> list[dict[str, Any]]:
        _, disabled = tool_access(self.profile, self._run_async)
        return [tool.to_dict() for name, tool in self._tools.items() if name not in disabled]

    def list_resources(self) -> list[dict[str, Any]]:
        return [resource.to_dict() for resource in self._resources.values()]

    def list_prompts(self) -> list[dict[str, Any]]:
        return [prompt.to_dict() for prompt in self._prompts.values()]

    def call_tool(self, name: str, arguments: dict[str, Any] | None = None, *,
                  forwarded_call: UUID | None = None) -> dict[str, Any]:
        call_id = str(forwarded_call or uuid4())
        token = TOOL_CALL_ID.set(call_id)
        try:
            return self._dispatch_tool(name, dict(arguments or {}), call_id, forwarded_call is not None)
        except Exception as exc:
            # 程序本身的错（不是业务上“不能这样办”）：报成“程序报错”异常进值班台，原样抛给调用方。
            from backend.modules.platform.operations.public import report_program_error_soon

            report_program_error_soon(f"工具 {name}", exc)
            raise
        finally:
            TOOL_CALL_ID.reset(token)

    def _dispatch_tool(self, name: str, arguments: dict[str, Any], call_id: str, forwarded: bool) -> dict[str, Any]:
        tool = self._tools.get(name)
        try:
            identity, disabled = tool_access(self.profile, self._run_async)
        except Exception:
            record_call(None, self.profile, self.surface, name, arguments, tool, "identity_or_policy_error", call_id, forwarded)
            raise
        decision = "unknown" if tool is None else "disabled" if name in disabled else "admitted"
        record_call(identity, self.profile, self.surface, name, arguments, tool, decision, call_id, forwarded)
        if tool is None:
            raise BizhubMcpError("unknown_tool", f"unknown tool: {name}")
        if name in disabled:
            raise BizhubMcpError("tool_disabled", "此账号或角色已停用这项工具")
        method_name = f"_tool_{name}"
        method = getattr(self, method_name, None)
        if method is None:
            raise BizhubMcpError("tool_not_implemented", f"tool is not implemented: {name}")
        return method(arguments)

    def read_resource(self, uri: str) -> dict[str, Any]:
        if uri == "bizhub://runtime/live-paths":
            live = _live_paths()
            if "site" in live:
                live = {
                    "live_site": live["site"],
                    "tencent_ssh": live["ssh"],
                    "live_backend": live["backend"],
                    "live_backend_repo": live["repo"],
                }
            return {
                "uri": uri,
                "mime_type": "application/json",
                "text": json.dumps(
                    {
                        "schema_version": RESOURCE_SCHEMA_VERSION,
                        **live,
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            }
        if uri == "bizhub://platform/modules":
            return {
                "uri": uri,
                "mime_type": "application/json",
                "text": json.dumps(
                    {
                        "schema_version": RESOURCE_SCHEMA_VERSION,
                        "modules": list_module_manifests(),
                    },
                    ensure_ascii=False,
                    indent=2,
                ),
            }
        if uri == "bizhub://platform/system-map":
            return {
                "uri": uri,
                "mime_type": "application/json",
                "text": json.dumps(build_system_map(), ensure_ascii=False, indent=2),
            }
        if uri == "bizhub://platform/manifest-drift":
            return {
                "uri": uri,
                "mime_type": "application/json",
                "text": json.dumps(
                    self._check_manifest_drift_against_current_source(),
                    ensure_ascii=False,
                    indent=2,
                ),
            }
        if uri.startswith("bizhub://project-history/search"):
            parsed = urlparse(uri)
            query = parse_qs(parsed.query).get("q", [""])[0]
            payload = self._tool_history_search_project_history({"query": query, "limit": 10})
            return {
                "uri": uri,
                "mime_type": "application/json",
                "text": json.dumps(payload, ensure_ascii=False, indent=2),
            }
        resource_to_path = {
            "bizhub://contracts/current-rules": "CURRENT_RULES.md",
            "bizhub://contracts/resident-ai": "docs/current-contracts/resident-ai.md",
            "bizhub://contracts/agent-models": "docs/current-contracts/agent-models.md",
            "bizhub://contracts/script-index": "docs/current-contracts/script-index.md",
            "bizhub://contracts/agent-convergence": "docs/current-contracts/bizhub-agent-convergence.v1.json",
        }
        relative = resource_to_path.get(uri)
        if not relative:
            raise BizhubMcpError("unknown_resource", f"unknown resource: {uri}")
        path = _safe_doc_path(self.repo_root, relative)
        mime_type = "application/json" if path.suffix == ".json" else "text/markdown"
        text = path.read_text(encoding="utf-8")
        if mime_type == "application/json":
            text = json.dumps(json.loads(text), ensure_ascii=False, indent=2)
        else:
            text = _truncate(text)
        return {
            "uri": uri,
            "mime_type": mime_type,
            "text": text,
        }

    def get_prompt(self, name: str) -> dict[str, Any]:
        prompt = self._prompts.get(name)
        if not prompt:
            raise BizhubMcpError("unknown_prompt", f"unknown prompt: {name}")
        return {
            "name": prompt.name,
            "title": prompt.title,
            "description": prompt.description,
            "messages": [
                {
                    "role": "user",
                    "content": {"type": "text", "text": prompt.template},
                }
            ],
        }

    def _run_async(self, awaitable: Any) -> Any:
        try:
            asyncio.get_running_loop()
        except RuntimeError:
            has_running_loop = False
        else:
            has_running_loop = True
        if has_running_loop:
            raise BizhubMcpError(
                "mcp_async_context_unsupported",
                "sync MCP service cannot publish from inside an existing event loop; call the backend publish service directly",
            )
        # Running the coroutine outside the probe's ``except`` block keeps the
        # real failure first in the reported traceback. Inside it, every error
        # escaping the tool was chained onto ``RuntimeError: no running event
        # loop``, so a truncated relay stderr showed only that probe noise.
        return asyncio.run(awaitable)

    def _resident_ai_publish_allowed(self, *, dry_run: bool) -> None:
        if dry_run:
            return
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "resident_ai_write_profile_denied",
                "non-dry-run Resident AI publish requires production-agent or operator profile",
            )

    def _authorize_agent_task(self, tool_name: str) -> dict[str, str]:
        self._resident_ai_publish_allowed(dry_run=False)
        if tool_name not in self._tools:
            raise BizhubMcpError("agent_task_tool_disabled", "the Host tool is no longer enabled")
        # The actor label supplied in tool arguments is audit data, not identity.
        return {"actor_ref": f"mcp-host:{self.profile}"}

    def _relay_live_host(
        self,
        tool_name: str,
        arguments: dict[str, Any],
        *,
        profile: str | None = None,
        surface: str = "all",
        allow_subprocess: bool | None = None,
        timeout_seconds: int = 300,
        error_code: str = "tencent_tool_failed",
        invalid_code: str = "tencent_tool_invalid_output",
        planned: dict[str, Any] | None = None,
        force_allow_business_write: bool = False,
        allowed_keys: frozenset[str] | None = None,
        reject_remote_planned: bool = False,
    ) -> dict[str, Any]:
        """线上常驻工具服务 SSH 转发唯一入口（收拢所有工具的远端执行与防递归校验）。"""

        remote_arguments = {
            key: deepcopy(value)
            for key, value in arguments.items()
            if key not in {"allow_subprocess", "target"}
            and (allowed_keys is None or key in allowed_keys)
        }
        if force_allow_business_write:
            remote_arguments["allow_business_write"] = True
        execute = bool(arguments.get("allow_subprocess")) if allow_subprocess is None else bool(allow_subprocess)
        payload = relay_tencent_tool(
            tool_name,
            remote_arguments,
            profile=profile or self.profile,
            surface=surface,
            cwd=self.repo_root,
            allow_subprocess=execute,
            timeout_seconds=timeout_seconds,
            error_code=error_code,
            invalid_code=invalid_code,
            planned=planned,
        )
        if reject_remote_planned and execute and payload.get("status") == "planned":
            raise BizhubMcpError(
                invalid_code,
                f"remote {tool_name} answered with a planned/relayed payload instead of executing locally",
            )
        return _json_ready(payload)

    def _relay_to_deployment(self, tool: str, arguments: dict[str, Any]) -> dict[str, Any] | None:
        """Deployment data is read where it lives: on the live-facing profiles an implicit call runs on Tencent.

        Returns None when the call is local (dev surface, an injected session
        factory, explicit ``target=local``, or a local profile).
        """
        if self.surface == "dev":
            return None
        target = str(arguments.get("target") or "").strip()
        if not target:
            target = (
                "tencent_live"
                if self.profile in {"live-readonly", "production-agent"}
                and self._resident_ai_session_factory is None
                else "local"
            )
        if target not in {"local", "tencent_live"}:
            raise BizhubMcpError("invalid_target", "target must be local or tencent_live")
        if target == "local":
            return None
        return self._relay_live_host(
            tool,
            arguments,
            profile=self.profile,
            allow_subprocess=bool(arguments.get("allow_subprocess")),
            timeout_seconds=900,
        )

    def _resident_ai_session_factory_or_default(self) -> Any:
        if self._resident_ai_session_factory is not None:
            return self._resident_ai_session_factory
        from backend.database import async_session

        return async_session

    def _build_tools(self) -> dict[str, BizhubMcpTool]:
        tools = [
            BizhubMcpTool(
                name="live_read_message_image_metadata",
                namespace="live_read",
                title="Inspect one existing message image without fetching it",
                description=(
                    "Read only one message/index's existing local bytes. Returns exactly exists, "
                    "is_original (true=archive-certified, false=explicit thumbnail, null=unproven), "
                    "size and sha256. Missing bytes have null size/hash; unknown originals remain null. "
                    "Never returns paths/images, downloads media, attaches paths or writes caches. "
                    "One file, at most 32MiB; unsafe paths, non-files and oversized/changing files fail."
                ),
                canonical_owner="backend/modules/platform/source_ingress/message_media_identity_service.py:inspect_message_image_metadata",
                input_schema=_json_schema({
                    "message_id": {"type": "integer", "minimum": 1, "maximum": 2**31 - 1},
                    "index": {"type": "integer", "minimum": 0, "maximum": 23},
                    "target": {"type": "string", "enum": ["local", "tencent_live"]},
                    "allow_subprocess": {"type": "boolean"},
                }, required=["message_id"]),
                open_world=True,
            ),
            BizhubMcpTool(
                name="context_get_startup_context",
                namespace="context",
                title="Get BizHub startup context",
                description="Return current repo, live path, required rules, and production-agent safety boundaries.",
                canonical_owner="CURRENT_RULES.md + runtime-environment contract",
                input_schema=_json_schema({}),
            ),
            BizhubMcpTool(
                name="context_get_task_boundary",
                namespace="context",
                title="Classify task boundary",
                description="Classify a user prompt into diagnosis, safe_fix, operator, deploy, or draft_only hints.",
                canonical_owner="CURRENT_RULES.md + change-triage contract",
                input_schema=_json_schema({"prompt": {"type": "string"}}, required=["prompt"]),
            ),
            BizhubMcpTool(
                name="docs_search_contracts",
                namespace="docs",
                title="Search BizHub contracts",
                description="Search README, CURRENT_RULES, current-contracts, and brain maps.",
                canonical_owner="README + docs/current-contracts",
                input_schema=_json_schema(
                    {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": self.max_search_results},
                    },
                    required=["query"],
                ),
            ),
            BizhubMcpTool(
                name="docs_get_contract",
                namespace="docs",
                title="Read a BizHub contract",
                description="Read one contract or top-level rule document by safe relative path or contract name.",
                canonical_owner="docs/current-contracts",
                input_schema=_json_schema(
                    {
                        "contract": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 1000, "maximum": self.max_text_chars},
                    },
                    required=["contract"],
                ),
            ),
            BizhubMcpTool(
                name="docs_get_brainmap",
                namespace="docs",
                title="Read a BizHub brain map",
                description="Read one brain map module from the deployment brainmap registry.",
                canonical_owner="deployment brainmap registry",
                input_schema=_json_schema(
                    {
                        "module": {"type": "string"},
                        "max_chars": {"type": "integer", "minimum": 1000, "maximum": self.max_text_chars},
                    },
                    required=["module"],
                ),
            ),
            BizhubMcpTool(
                name="history_search_project_history",
                namespace="history",
                title="Search project history fallback",
                description="Search local project history documents. This is for historical evidence, not current live facts.",
                canonical_owner="project_history read layer + CHANGELOG fallback",
                input_schema=_json_schema(
                    {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": self.max_search_results},
                    },
                    required=["query"],
                ),
            ),
            BizhubMcpTool(
                name="platform_list_modules",
                namespace="platform",
                title="List module manifests",
                description="List BizHub module_manifest.v1 summaries, optionally filtered by category.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema(
                    {
                        "category": {"type": "string"},
                        "include_details": {"type": "boolean"},
                    }
                ),
            ),
            BizhubMcpTool(
                name="platform_get_module_manifest",
                namespace="platform",
                title="Read one module manifest",
                description="Return one module_manifest.v1 record for a BizHub module.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema({"module_id": {"type": "string"}}, required=["module_id"]),
            ),
            BizhubMcpTool(
                name="platform_get_system_map",
                namespace="platform",
                title="Read BizHub system map",
                description="Return module route/API/writer/health/evidence/action-guidance indexes generated from module manifests.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema({}),
            ),
            BizhubMcpTool(
                name="platform_query_fact",
                namespace="platform",
                title="Run one registered business fact",
                description=(
                    "Answer a registered business question. Give a fact_id from the business-fact "
                    "registry (call with no fact_id to list them) plus that fact's params; the call is validated and dispatched "
                    "to the owning module's read-only reader. The result carries the scope actually "
                    "queried, the official sources, the measure/口径 notes and freshness "
                    "(generated_at, data_as_of, cache). Facts bound to a generic SQL/semantic tool "
                    "(readonly_query, knowledge_search) are refused "
                    "and keep their existing path. Call with no fact_id to list the queryable facts. "
                    "target picks the environment: tencent_live relays the read over the existing "
                    "read-only SSH forwarding (never a local fallback, never a database copy), "
                    "local reads an explicit db_path or the injected session fixture. The live-readonly "
                    "profile defaults to tencent_live so it never silently answers from a Mac dev "
                    "database; every payload reports the environment it actually executed in."
                ),
                canonical_owner=(
                    "backend/modules/platform/agent_interface/business_fact_query_service.py"
                ),
                input_schema=_json_schema(
                    {
                        "fact_id": {"type": "string"},
                        "params": {"type": "object"},
                        "target": {"type": "string", "enum": ["local", "tencent_live"]},
                        "allow_subprocess": {"type": "boolean"},
                    }
                ),
            ),
            BizhubMcpTool(
                name="platform_check_manifest_drift",
                namespace="platform",
                title="Check module manifest drift",
                description=(
                    "Verify module_manifest.v1 route/API/service/table/writer declarations against repo-local code. "
                    "This is read-only and can produce a Resident AI agent_report payload for derived observations."
                ),
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema({"module_id": {"type": "string"}}),
            ),
            BizhubMcpTool(
                name="module_explain_metric",
                namespace="platform",
                title="Explain a module metric",
                description="Explain a metric from module_manifest.v1, including formal API and evidence pointers. This does not query live data.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema(
                    {
                        "module_id": {"type": "string"},
                        "metric": {"type": "string"},
                    },
                    required=["module_id", "metric"],
                ),
            ),
            BizhubMcpTool(
                name="module_get_evidence",
                namespace="platform",
                title="Find module evidence pointers",
                description="Resolve evidence refs declared in module_manifest.v1. This returns pointers only and does not fetch protected evidence.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema(
                    {
                        "ref": {"type": "string"},
                        "module_id": {"type": "string"},
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "allow_subprocess": {"type": "boolean"},
                        "include_bounded_preview": {"type": "boolean"},
                        "preview_limit": {"type": "integer", "minimum": 0, "maximum": 5},
                    },
                    required=["ref"],
                ),
            ),
            BizhubMcpTool(
                name="module_list_anomalies",
                namespace="platform",
                title="List module anomaly contracts",
                description="List anomaly sources and close rules declared in module_manifest.v1. This does not query live anomaly rows.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py",
                input_schema=_json_schema(
                    {
                        "module_id": {"type": "string"},
                        "severity": {"type": "string"},
                    }
                ),
            ),
            BizhubMcpTool(
                name="module_preview_action",
                namespace="platform",
                title="Preview module action protocol",
                description="Preview action governance and module_action_guidance.v1 for a module. This does not execute, apply, query live systems, or write business facts.",
                canonical_owner="backend/kernel/rule_governance/module_manifest_service.py + existing module owners",
                input_schema=_json_schema(
                    {
                        "module_id": {"type": "string"},
                        "action": {"type": "object"},
                    },
                    required=["module_id", "action"],
                ),
            ),
            BizhubMcpTool(
                name="ops_find_related_scripts",
                namespace="ops",
                title="Find registered scripts",
                description="Search scripts/registry/scripts.json and return policy/risk metadata.",
                canonical_owner="scripts/registry/scripts.json",
                input_schema=_json_schema(
                    {
                        "query": {"type": "string"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": self.max_search_results},
                    },
                    required=["query"],
                ),
            ),
            BizhubMcpTool(
                name="ops_list_registered_scripts",
                namespace="ops",
                title="List registered scripts",
                description=(
                    "List scripts exposed through the single dynamic MCP registry surface. "
                    "This replaces one-MCP-tool-per-script wrappers."
                ),
                canonical_owner="scripts/registry/scripts.json + backend/modules/platform/agent_interface/bizhub_mcp_service.py",
                input_schema=_json_schema(
                    {
                        "category": {"type": "string"},
                        "policy": {"type": "string"},
                        "status": {"type": "string"},
                        "include_deprecated": {"type": "boolean"},
                        "limit": {"type": "integer", "minimum": 1, "maximum": MAX_SCRIPT_LIST_LIMIT},
                        "offset": {"type": "integer", "minimum": 0},
                    }
                ),
            ),
            BizhubMcpTool(
                name="ops_get_registered_script",
                namespace="ops",
                title="Read one registered script",
                description="Return one script registry row plus resolved file path and MCP execution boundary.",
                canonical_owner="scripts/registry/scripts.json",
                input_schema=_json_schema({"script": {"type": "string"}}, required=["script"]),
            ),
            BizhubMcpTool(
                name="ops_plan_registered_script",
                namespace="ops",
                title="Plan a registered script run",
                description=(
                    "Resolve one scripts/registry/scripts.json entry into the exact command, typed action, "
                    "timeout and execution gates that ops_run_registered_script would enforce. "
                    "It never executes; the dev surface plans, the data surface runs."
                ),
                canonical_owner="scripts/registry/scripts.json + backend/modules/platform/agent_interface/bizhub_mcp_service.py",
                input_schema=_json_schema(
                    {
                        "script": {"type": "string"},
                        "action": {"type": "string"},
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 900},
                    },
                    required=["script"],
                ),
            ),
            BizhubMcpTool(
                name="ops_run_registered_script",
                namespace="ops",
                title="Run registered script through registry",
                description=(
                    "Run a script only through scripts/registry/scripts.json. "
                    "Read-only scripts can run with their default action. Mutating scripts "
                    "must declare a typed mcp_actions allowlist in the registry and also require "
                    "production-agent/operator profile plus allow_mutation=true. Arbitrary argv is forbidden."
                ),
                canonical_owner="scripts/registry/scripts.json + backend/modules/platform/agent_interface/bizhub_mcp_service.py",
                input_schema=_json_schema(
                    {
                        "script": {"type": "string"},
                        "action": {"type": "string"},
                        "timeout_seconds": {"type": "integer", "minimum": 1, "maximum": 900},
                        "allow_mutation": {"type": "boolean"},
                    },
                    required=["script"],
                ),
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_get_collaboration_status",
                namespace="agent",
                title="Read multi-agent collaboration status",
                description=(
                    "Read the production collaboration status across MCP, Resident AI, "
                    "group agents, mail agent, Codex patrol, and director consumers."
                ),
                canonical_owner="docs/current-contracts/bizhub-agent-convergence.v1.json",
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "allow_subprocess": {"type": "boolean"},
                        "include_recent": {"type": "boolean"},
                    }
                ),
            ),
            BizhubMcpTool(
                name="agent_list_company_tools",
                namespace="agent",
                title="List company agent tools",
                description="List the existing growth, processing, trade, and mail agent runner tools exposed through the shared orchestrator.",
                canonical_owner=_provider_module_owner(
                    mcp_interface_slots().company_tools, "list_tools"
                ),
                input_schema=_json_schema({}),
            ),
            BizhubMcpTool(
                name="agent_get_business_write_ownership",
                namespace="agent",
                title="Read business fact writer ownership",
                description=(
                    "Return the canonical backend writer owner for each business record type. "
                    "MCP/SDK may delegate to these owners, but must not duplicate business SQL."
                ),
                canonical_owner="backend/kernel/runtime/business_write_ownership_service.py",
                input_schema=_json_schema({"record_type": {"type": "string"}}),
            ),
            BizhubMcpTool(
                name="agent_recheck_source_image_fact",
                namespace="agent",
                title="Blind-read one fact from an original source image",
                description=(
                    "Resolve one exact WeChat source image and run the current independent visual "
                    "verifier on one identified field. Stored OCR and formal candidate values are "
                    "excluded from the visual request. For collection fields, locate the exact row "
                    "with an existing safe row label (subject_ref) or a 0-based integer item_index; "
                    "a candidate subject name is not a row locator. This tool is read-only and returns "
                    "a source image hash plus a tool-attested evidence reference."
                    " With metadata_only=true, read only canonical source/media metadata by message_id; "
                    "no model call is made. Otherwise record_type and field are required."
                    " With source_text_only=true and record_type, read literal original page text "
                    "including table headers/rows and handwritten qualifications; omit field, "
                    "subject_ref and item_index. This is source evidence, not a verified Owner field "
                    "or an instruction to adopt a quantity."
                ),
                canonical_owner=(
                    "backend/modules/platform/agent_runtime/business_agent_source_image_recheck_service.py + "
                    "backend/modules/platform/agent_runtime/business_agent_visual_verifier.py"
                ),
                input_schema=_json_schema(
                    {
                        "target": {
                            "type": "string",
                            "enum": ["tencent_live", "local"],
                        },
                        "message_id": {"type": "integer", "minimum": 1},
                        "metadata_only": {"type": "boolean"},
                        "source_text_only": {"type": "boolean"},
                        "record_type": {"type": "string"},
                        "field": {"type": "string", "description": "Exact field path; for a collection prefer entries[0].weight_g. An entries[].weight_g template requires item_index unless the Owner registers a safe row label."},
                        "subject_ref": {"type": "string", "description": "Owner-registered independent row label only; a candidate crystal number/name does not replace a structural row index."},
                        "item_index": {"type": "integer", "minimum": 0, "maximum": 500, "description": "0-based original image row index, required with a [] field template when no registered independent row label exists."},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["message_id"],
                ),
                read_only=True,
                destructive=False,
                idempotent=True,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_view_source_images",
                namespace="agent",
                title="Look at a source's original images and its neighbours in the same group",
                description=(
                    "Duty desk only. Returns the original images of one business-group source message "
                    "(message_id from the case refs) plus the messages just before and after it in the "
                    "same group (default 8 each, at most 20), in time order with message id, time, sender "
                    "and any text, so you can look at the whole batch yourself. Images come back as MCP "
                    "image content for this session's model only: nothing is stored, cached or logged. "
                    "At most 30 images per call; the anchor's images come first. Production defaults to Tencent."
                ),
                canonical_owner=(
                    "backend/modules/platform/agent_runtime/business_agent_source_image_recheck_service.py:"
                    "read_source_image_batch"
                ),
                input_schema=_json_schema(
                    {
                        "message_id": {"type": "integer", "minimum": 1},
                        "before": {"type": "integer", "minimum": 0, "maximum": 20},
                        "after": {"type": "integer", "minimum": 0, "maximum": 20},
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["message_id"],
                ),
                read_only=True,
                destructive=False,
                idempotent=True,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_continue_answered_review",
                namespace="agent",
                title="Continue one answered Business Agent Review",
                description=(
                    "Apply the owner's recorded words (answer_id owner-words:<id>), or the duty desk's own finding "
                    "from source messages it re-read (answer_id source-evidence:<message ids>), to one pending WeChat Review. "
                    "The tool accepts registered Owner fields even when absent from the editable payload, and registered Owner actions shown on the Review. It can reclassify a wrong "
                    "top-level type using only target-registered fact fields, stage bounded "
                    "master-data drafts, delegate one answer-bound slice stocktake through "
                    "the existing inventory owner, or terminalize the whole source through the registered "
                    "ignore Owner when disposition=ignore_source. It delegates the final action to "
                    "the existing Review/Owner preview-apply-readback path in one transaction. "
                    "Use mode=preview without resolution to read the registered fields and actions, or with resolution for a read-only Owner preview. Production defaults to Tencent; "
                    "direct SQL and local-test-database writes are not used for live execution."
                ),
                canonical_owner=(
                    "backend/modules/platform/agent_runtime/answered_review_execution_service.py + "
                    "backend/modules/platform/agent_runtime/business_agent_manual_review.py"
                ),
                input_schema=_json_schema(
                    {
                        "target": {
                            "type": "string",
                            "enum": ["tencent_live", "local"],
                        },
                        "event_key": {"type": "string"},
                        "mode": {"type": "string", "enum": ["preview", "apply"]},
                        "review_id": {"type": "integer", "minimum": 1},
                        "source_message_id": {"type": "integer", "minimum": 1},
                        "answer_id": {"type": "string", "description": "owner-words:<id> with answer_text = the exact text of that owner_words/owner_replies entry from duty_board (the owner's own words are the authority); or source-evidence:<id>[,<id>...] naming the source messages you re-read yourself, with answer_text = your one-sentence finding (the messages must exist; the Owner still previews, applies and reads back)."},
                        "answer_text": {"type": "string"},
                        "resolution": {
                            "type": "object",
                            "properties": {
                                "record_type": {"type": "string"},
                                "disposition": {
                                    "type": "string",
                                    "enum": ["apply", "ignore_source"],
                                },
                                "occurrence_decision": {
                                    "type": "string", "enum": ["distinct"],
                                    "description": "Only when the owner's words say this is another occurrence; the server binds it to the single duplicate risk's source and collision identity and rechecks the original Owner.",
                                },
                                "business_action": {
                                    "type": "object",
                                    "properties": {"action_id": {"type": "string"}, "arguments": {"type": "object"}},
                                    "required": ["action_id"],
                                    "additionalProperties": False,
                                    "description": "One action registered by this Review's Owner, with its declared arguments.",
                                },
                                "field_updates": {"type": "object", "description": "Only fields established by the answer (owner's words or your source evidence), as JSON Pointers relative to editable_owner_command.payload (for example /items/0/weight_g). Fresh source facts must not be attributed to the owner."},
                                "use_current_source_candidate": {
                                    "type": "boolean",
                                    "description": "Request the server's unique persisted re-identification for the same original source and Owner object as the baseline. No caller payload or Decision ID is accepted. Original-answer field_updates override only their own authorized facts; changed source risks remain open. Missing or ambiguous source identity rejects without business writes.",
                                },
                                "confirm_as_is": {
                                    "type": "boolean",
                                    "description": "Only when the answer says to post the Review payload unchanged (按原样入账). With disposition=apply and no other resolution; the Owner still previews, applies and reads back.",
                                },
                                "slice_inventory_stocktake": {
                                    "type": "object",
                                    "properties": {
                                        "spec_path": {"type": "string"},
                                        "sale_quantity_path": {"type": "string"},
                                        "stocktake_date": {
                                            "type": "string",
                                            "format": "date",
                                        },
                                        "uncoated_quantity": {
                                            "type": "integer",
                                            "minimum": 0,
                                        },
                                        "coated_quantity": {
                                            "type": "integer",
                                            "minimum": 0,
                                        },
                                        "coating_outstanding_quantity": {
                                            "type": "integer",
                                            "minimum": 0,
                                        },
                                        "expected_balance_quantity": {
                                            "type": "integer",
                                            "minimum": 0,
                                        },
                                    },
                                    "required": [
                                        "spec_path",
                                        "sale_quantity_path",
                                        "stocktake_date",
                                        "uncoated_quantity",
                                        "coated_quantity",
                                        "coating_outstanding_quantity",
                                        "expected_balance_quantity",
                                    ],
                                    "additionalProperties": False,
                                },
                                "master_data": {
                                    "type": "array",
                                    "items": {
                                        "type": "object",
                                        "properties": {
                                            "domain": {
                                                "type": "string",
                                                "enum": [
                                                    "party",
                                                    "product",
                                                    "spec",
                                                    "unit",
                                                    "material",
                                                ],
                                            },
                                            "canonical_name": {"type": "string"},
                                            "formal_ref": {"type": "string", "description": "An existing formal object you chose, as domain:id (e.g. material:81), instead of canonical_name: the id goes to bind_paths as is; keep the row's name as the source wording."},
                                            "attributes": {"type": "object"},
                                            "bind_paths": {
                                                "description": "JSON Pointers to empty registered identifier fields for this domain (party: /supplier_party_id, /customer_party_id, etc.). Never bind a name/text field; confirm names separately in field_updates. The gateway fills the resulting entity ID.",
                                                "type": "array",
                                                "items": {"type": "string"},
                                            },
                                        },
                                        "required": [
                                            "domain",
                                            "bind_paths",
                                        ],
                                    },
                                },
                            },
                        },
                        "allow_business_write": {"type": "boolean"},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    # 微信待审另须 review_id / source_message_id / resolution（执行器自己校验）；邮件待审只给答复身份。
                    required=["event_key"],
                ),
                read_only=False,
                destructive=True,
                idempotent=True,
                open_world=True,
            ),
            BizhubMcpTool(
                name="duty_board",
                namespace="agent",
                title="Duty board: claim one case, note, ask the owner, rerun with a hint, finish",
                description=(
                    "The duty board for one-shot duty agents: each start does one case and exits. "
                    "Cases are ERPNext ToDos; progress, questions and owner replies are comments on them. "
                    "action=next atomically claims the next case (owner-answered first, then new pending "
                    "reviews / resident attention needing judgment / technical failures, then released "
                    "ones) and returns the case references (read them with platform_query_fact), the "
                    "owner's words and the task's notes; preview=true only shows what would be claimed. "
                    "With the returned task_id + claim_token: action=note records progress (release=true "
                    "puts the case back without a result); action=ask records one plain-Chinese question "
                    "(optional 2-3 text suggestions) on the ToDo and reassigns it to the owner, who reads it "
                    "on the web list (no WeChat push); the task waits until the owner replies; action=rerun makes the employee agent "
                    "re-read with a text hint. A quarantined WeChat task recovers the failed members of its own batch "
                    "without review_id or additional source_message_ids; action=finish ends it as done (with the "
                    "Owner's formal readback), dev (a program problem, kept off the owner's list), "
                    "not_needed (the source is formally closed) or shelved (the owner replied to leave it "
                    "for now: the source stays open). A dev result carries dev_level (config/private/generic; "
                    "unsure = the higher one) and, when the claim's open_dev_handoffs already holds the same program gap, same_as; a done result that changed posted data carries owner_notice. "
                    "action=handoffs (read-only, no claim) lists dev handoffs finished after since, with the live code_version; action=fixed (task_key, issue, commit) is for the hourly Mac job: the handoff's issue is closed and its fix commit is live, so the board looks at that case once more (dev handoffs are no longer retried on every new version); action=escalate (task_key, question, "
                    "suggestions) is for the private-fix worker when a tier-2 fix fails: it asks this company's admin on that ToDo. For a related case, use related_reply_id only after "
                    "confirming the same object, operation and blocker, with no newer evidence. "
                    "This carries the hold only. Business writes still go only through "
                    "the existing Owner tools (preview -> apply -> readback). Production defaults to Tencent."
                ),
                canonical_owner="backend/modules/platform/message_operations/duty_board.py:call_duty_board",
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "action": {"type": "string", "enum": ["next", "note", "ask", "rerun", "finish", "handoffs", "fixed", "escalate", "beat"]},
                        "job": {"type": "string", "enum": ["dev_handoffs", "private_fix"], "description": "action=beat: the hourly Mac job reporting one finished round (its heartbeat)."},
                        "task_key": {"type": "string", "description": "action=escalate / fixed: the dev handoff's task_key from action=handoffs."},
                        "issue": {"type": "integer", "description": "action=fixed: the closed dev-handoff issue number."},
                        "commit": {"type": "string", "description": "action=fixed: the fix commit now live (empty when the issue was closed without a fix)."},
                        "since": {"type": "string", "description": "action=handoffs (read-only): ISO time; list dev handoffs finished after it."},
                        "dev_level": {"type": "string", "enum": ["config", "private", "generic"], "description": "action=finish outcome=dev: config = ERPNext setting/field the duty desk cannot change itself; private = this company's private extension needs a rule or code; generic = the shared extension. Unsure = the higher level (generic is the default)."},
                        "owner_notice": {"type": "string", "description": "action=finish outcome=done after changing posted data for the owner: one plain sentence telling the owner what was changed (shown in his handled list)."},
                        "same_as": {"type": "string", "description": "action=finish outcome=dev: task_id from the claim's open_dev_handoffs when this is the same program gap as that earlier handoff (same failing entry and reason, even on another document or a re-read of the same messages); it joins that handoff's issue instead of opening a new one. Leave empty when it is a different problem."},
                        "preview": {"type": "boolean", "description": "action=next: show without claiming."},
                        "preview_all": {"type": "boolean", "description": "action=next: release check only; assemble every claimable or paused case without claiming or heartbeat, report failures."},
                        "task_id": {"type": "string", "description": "The ToDo number returned by action=next."},
                        "claim_token": {"type": "string"},
                        "note": {"type": "string"},
                        "release": {"type": "boolean"},
                        "question": {"type": "string", "description": "Plain Chinese for the owner in three short lines (what you verified / where it is stuck / your recommendation with a short reason), under 200 characters; no document numbers, account codes, row numbers, field names or English codes (keep those in your note)."},
                        "suggestions": {"type": "array", "items": {"type": "string"}, "maxItems": 3, "description": "2-3 short decisions (15-25 characters each: the business choice and its direct effect, no accounting steps), the recommended one first; 先挂着 is added automatically."},
                        "hint": {"type": "string", "description": "Clarification the employee agent reads on rerun."},
                        "review_id": {"type": "integer", "description": "action=rerun: defaults to the task's own review."},
                        "source_message_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "action=rerun: same-group source messages the hint relies on that the review's own batch lacks (e.g. a later correction); they join the employee's re-read."},
                        "outcome": {"type": "string", "enum": ["done", "dev", "not_needed", "shelved", "watch"], "description": "watch = an open anomaly only needs watching, not handling: it becomes 关注 with summary as the reason (the owner can turn it back)."},
                        "related_reply_id": {"type": "string", "description": "For shelved only: the original owner reply id (owner_words id) on the same verified work item."},
                        "summary": {"type": "string"},
                        "readback": {"description": "action=finish outcome=done: the Owner's formal readback."},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["action"],
                ),
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_relay_owner_correction",
                namespace="agent",
                title="Correct, void or add a booked record through the unified correction entry",
                description=(
                    "The one entry for changing already-booked business data, the same page-edit Owner "
                    "(preview_business_edit / apply_business_edit) the management pages use: linkage checks, "
                    "Owner correction and audit stay authoritative. Registered datasets (each handed to its "
                    "Owner) carry the richest linkage; dataset_key may also be a table name. Any other ERPNext "
                    "document goes through the generic dataset erpnext.document (row_key \"<DocType>:<name>\", "
                    "patch {\"fields\": {field: value}, \"rows\": [{\"row\": child row name, field: value}]}): a "
                    "submitted one is natively cancelled and amended, an unsubmitted one saved in place, after a "
                    "full snapshot attached to the original; ERPNext reads every written field back and checks the "
                    "voucher's ledger balance in the same transaction and rolls the whole write back on any "
                    "mismatch. Users, roles, permissions and settings are not edited there. Basis: either the owner's words verbatim in owner_quote, or "
                    "evidence_message_ids (the source messages you re-read yourself) and/or evidence_mail_ids "
                    "(the source emails, by mail archive number) with owner_quote holding your one-sentence finding. For every patched field pass the value you saw in "
                    "expected_original; a changed row is rejected. void=true voids the row instead (empty patch; "
                    "expected_original carries the values seen): the row is voided by its Owner. create=true "
                    "adds one record through the dataset's Owner, such as an ERPNext receipt with "
                    "sales_money.payment: patch carries its fields, expected_original is empty, row_key is empty. replace=true "
                    "swaps a record that cannot be edited in place (e.g. a purchase tax invoice's number or face amount) for a new one: "
                    "the old one is voided and the new one booked, in one transaction. Preview "
                    "builds it in a savepoint and rolls back, apply rebuilds it and reads it back. mode=preview "
                    "first, then mode=apply with its preview_hash and acknowledge_warnings only for warnings "
                    "you accept. Production defaults to Tencent."
                ),
                canonical_owner=(
                    "backend/modules/platform/evidence/business_edit_service.py:relay_owner_business_edit"
                ),
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "dataset_key": {"type": "string", "description": "Edit dataset key or table name, e.g. sales_money.payment."},
                        "row_key": {"type": "string", "description": "Row key as the edit dataset names it; empty with create."},
                        "patch": {"type": "object", "description": "Only the fields the owner asked to change; {} with void."},
                        "void": {"type": "boolean", "description": "Void this row instead of patching it."},
                        "create": {"type": "boolean", "description": "Add one new record; patch holds its fields."},
                        "replace": {"type": "boolean", "description": "Replace this record with a new one (e.g. a purchase tax invoice whose number or face amount was booked wrong): the old one is voided and a new one booked with the patched fields, in one transaction. Only for datasets whose can_replace is true; patch holds the replace_fields that differ, expected_original their current values."},
                        "expected_original": {"type": "object", "description": "Current value you saw for every patched field."},
                        "current_names": {"type": "boolean", "description": "true when every document name you give (row_key and names inside patch) was read from the current ERPNext site, e.g. with the erpnext read tools: they are used as given. Omit for a name saved before the site switch, which is first matched to the document that carries it as its old name; a current name that is also another document's old name is only reached with true."},
                        "owner_quote": {"type": "string", "description": "The owner's words verbatim (requested_by=owner); the request's content when requested_by names someone else; or with evidence_message_ids / evidence_mail_ids your one-sentence finding."},
                        "requested_by": {"type": "string", "maxLength": 40, "description": "Whose words owner_quote is: owner for the owner's own words; otherwise who asked for it, e.g. 读方收口会话, 总管, 值班台 (recorded as their request, executed by this agent). Required unless evidence ids are given."},
                        "evidence_message_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "Source messages you re-read that prove the change, instead of owner words."},
                        "evidence_mail_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "Source emails (mail archive numbers, e.g. 414) you re-read that prove the change, instead of owner words."},
                        "relay_agent": {"type": "string", "description": "Short agent name: claude_code, codex, zcode, ..."},
                        "relay_session_ref": {"type": "string"},
                        "mode": {"type": "string", "enum": ["preview", "apply"]},
                        "acknowledge_warnings": {"type": "boolean"},
                        "expected_preview_hash": {"type": "string", "description": "preview_hash returned by mode=preview; required for mode=apply."},
                        "allow_business_write": {"type": "boolean"},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["dataset_key", "row_key", "patch", "expected_original", "owner_quote", "relay_agent", "mode"],
                ),
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_list_correction_datasets",
                namespace="agent",
                title="List what the unified correction entry can change",
                description=(
                    "Read-only catalog of the unified correction entry (agent_relay_owner_correction), generated from "
                    "the same edit-dataset registration the pages and the director use. For every dataset: its Chinese "
                    "name, the row_key form, whether a row can be edited / voided / a new record added (and whether "
                    "adding needs an anchor row of the same document), each field with its type and label, required "
                    "fields, cells that cannot be changed with the reason, and the Owner's usage hint. Look here "
                    "before changing, voiding or adding a booked record; a dataset or action that is not listed is "
                    "not available through the entry. Pass dataset_key to read one dataset only. Production "
                    "defaults to Tencent, so the list is the deployed registration."
                ),
                canonical_owner="backend/modules/platform/evidence/business_edit_service.py:edit_dataset_specs",
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "dataset_key": {"type": "string", "description": "Optional: one dataset key to read."},
                        "allow_subprocess": {"type": "boolean"},
                    }
                ),
            ),
            BizhubMcpTool(
                name="agent_relay_owner_workbench_entry",
                namespace="agent",
                title="Book one missing entry for one message",
                description=(
                    "Book one record missing from a WeChat message (e.g. a fee the reading never split out), "
                    "through the same workbench path the management page uses: "
                    "补审核单 (ensure_workbench_review) then 确认 (apply_workbench_manual_edit, Owner preview, apply "
                    "and readback). Only for a message with no pending Review; answer a pending Review through its "
                    "own entry instead. Pass the full editor payload for record_type and say whose basis it is, "
                    "exactly as agent_relay_owner_correction: requested_by=owner only for the owner's own words "
                    "about this entry; requested_by=<who asked> for someone else's request (a rule the owner stated "
                    "for other items is not the owner's words about this one); or evidence_message_ids for source "
                    "messages you re-read. The preview shows how the entry will be signed. mode=preview first, then "
                    "mode=apply with its preview_hash; a changed Owner preview or Review state is rejected, so the "
                    "same entry is never booked twice. Production defaults to Tencent."
                ),
                canonical_owner=(
                    "backend/modules/platform/source_ingress/wechat_workbench_service.py:relay_owner_workbench_entry"
                ),
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "message_id": {"type": "integer", "description": "WeChat message id the entry belongs to."},
                        "record_type": {"type": "string", "description": "Registered record type, e.g. procurement_batch."},
                        "payload": {"type": "object", "description": "Full workbench editor payload for record_type."},
                        "owner_quote": {"type": "string", "description": "The owner's words verbatim (requested_by=owner); the request's content when requested_by names someone else; or with evidence_message_ids your one-sentence finding."},
                        "requested_by": {"type": "string", "maxLength": 40, "description": "Whose words owner_quote is: owner for the owner's own words about this entry; otherwise who asked for it, e.g. 值班台, 总管. Required unless evidence_message_ids are given."},
                        "evidence_message_ids": {"type": "array", "items": {"type": "integer", "minimum": 1}, "description": "Source messages you re-read that prove the entry, instead of someone's words."},
                        "relay_agent": {"type": "string", "description": "Short agent name: claude_code, codex, zcode, ..."},
                        "relay_session_ref": {"type": "string"},
                        "mode": {"type": "string", "enum": ["preview", "apply"]},
                        "expected_preview_hash": {"type": "string", "description": "preview_hash returned by mode=preview; required for mode=apply."},
                        "allow_business_write": {"type": "boolean"},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["message_id", "record_type", "payload", "owner_quote", "relay_agent", "mode"],
                ),
                read_only=False,
                destructive=False,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_relay_owner_work_item_action",
                namespace="agent",
                title="Relay the owner's explicit choice on one todo item",
                description=(
                    "Apply the owner's explicit choice on one item of the unified todo list (要你处理) through "
                    "the same work-item action entry the web card, WeChat reply and director card use. Each "
                    "item lists its own actions (actions[].action_id), e.g. a mail review's acknowledge / apply_as_is "
                    "(已读，不用写库 / 按原样入账), a WeChat Review's apply_as_is (按原样入账) / ignore_source / handoff, an "
                    "attention item's acknowledge, a business anomaly's as_is / handoff. "
                    "The item's own Owner writes and reads back. Pass the owner's "
                    "words verbatim in owner_quote with requested_by=owner (signed by the same attribution as "
                    "agent_relay_owner_correction); only the owner's words about this item are accepted here, so an "
                    "answer given for another item or a general rule applied to this one goes through the unified "
                    "correction entry or the duty desk instead. mode=preview first, then mode=apply with its "
                    "preview_hash. Never choose an action the owner did not state. Production defaults to Tencent."
                ),
                canonical_owner=(
                    "backend/modules/platform/agent_runtime/work_item_action_service.py:apply_work_item_action"
                ),
                input_schema=_json_schema(
                    {
                        "target": {"type": "string", "enum": ["tencent_live", "local"]},
                        "item_key": {"type": "string", "description": "Todo item_key, e.g. review:mail:<mail_id>, review:wechat:<review_id>, attention:<observation_key>."},
                        "action_id": {"type": "string", "description": "One of the item's listed actions."},
                        "note": {"type": "string", "description": "Optional extra words; required for handoff."},
                        "owner_quote": {"type": "string", "description": "The owner's own words about this item, verbatim."},
                        "requested_by": {"type": "string", "description": "Must be owner: you state these are the owner's own words about this item."},
                        "relay_agent": {"type": "string", "description": "Short agent name: claude_code, codex, zcode, ..."},
                        "relay_session_ref": {"type": "string"},
                        "mode": {"type": "string", "enum": ["preview", "apply"]},
                        "expected_preview_hash": {"type": "string", "description": "preview_hash returned by mode=preview; required for mode=apply."},
                        "allow_business_write": {"type": "boolean"},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["item_key", "action_id", "owner_quote", "relay_agent", "mode"],
                ),
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="agent_run_company_tool",
                namespace="agent",
                title="Run one company agent tool",
                description=(
                    "Run one existing company agent runner through the shared orchestrator. "
                    "Business facts, if any, are still written only by the runner's existing backend gate/single-writer. "
                    "allow_business_write=true is required only for tools whose registered business_record_types "
                    "are non-empty (see agent_list_company_tools); read-only tools run without it."
                ),
                canonical_owner=(
                    _provider_module_owner(
                        mcp_interface_slots().company_tools, "run_tool"
                    )
                    + " + existing backend gates"
                ),
                input_schema=_json_schema(
                    {
                        "tool_name": {"type": "string"},
                        "arguments": {"type": "object"},
                        "target": {
                            "type": "string",
                            "enum": ["tencent_live", "local"],
                        },
                        "allow_business_write": {"type": "boolean"},
                        "allow_subprocess": {"type": "boolean"},
                    },
                    required=["tool_name"],
                ),
                read_only=False,
                destructive=True,
                idempotent=False,
                open_world=True,
            ),
            BizhubMcpTool(
                name="live_read_health",
                namespace="live_read",
                title="Plan or run live runtime health",
                description=(
                    "Return the read-only runtime health command by default; run only when allow_subprocess=true. "
                    "Executed output separates the immutable backend release marker, compatibility marker, "
                    "frontend deploy markers, and management/employee version files."
                ),
                canonical_owner="scripts/check_tencent_live_runtime_health.py",
                input_schema=_json_schema({"allow_subprocess": {"type": "boolean"}}),
                open_world=True,
            ),
        ]
        return {tool.name: tool for tool in tools}

    def _build_governance_tools(self) -> dict[str, BizhubMcpTool]:
        """Build-time tools stay outside the production Runtime tool registry."""

        tool = BizhubMcpTool(
            name="architecture_plan_rule_change",
            namespace="architecture",
            title="Plan a BizHub rule change",
            description=(
                "Read the generated repository manifest catalog, Profile rule index, and "
                "surface ownership audit to return one placement plan. This is read-only "
                "and never authorizes a write, install, migration, or deployment."
            ),
            canonical_owner="backend/kernel/rule_governance/__init__.py",
            input_schema=_json_schema(
                {
                    "profile_id": {"type": "string"},
                    "paths": {"type": "array", "items": {"type": "string"}},
                    "symbols": {"type": "array", "items": {"type": "string"}},
                    "rule_namespace": {"type": "string"},
                    "business_fact": {"type": "string"},
                }
            ),
        )
        return {tool.name: tool}

    def _build_resources(self) -> dict[str, BizhubMcpResource]:
        resources = [
            BizhubMcpResource("bizhub://contracts/current-rules", "Current Rules", "BizHub current operating rules."),
            BizhubMcpResource("bizhub://contracts/resident-ai", "Resident AI Contract", "Resident AI observation contract."),
            BizhubMcpResource("bizhub://contracts/agent-models", "Agent Models Contract", "Group agent model and gate contract."),
            BizhubMcpResource("bizhub://contracts/script-index", "Script Index", "Generated script risk index."),
            BizhubMcpResource(
                "bizhub://contracts/agent-convergence",
                "Agent Convergence Registry",
                "Machine-readable agent/MCP convergence registry.",
                mime_type="application/json",
            ),
            BizhubMcpResource(
                "bizhub://runtime/live-paths",
                "Live Runtime Paths",
                "Current production site, SSH alias, and backend repo paths.",
                mime_type="application/json",
            ),
            BizhubMcpResource(
                "bizhub://platform/modules",
                "BizHub Module Manifests",
                "module_manifest.v1 summaries for current BizHub modules.",
                mime_type="application/json",
            ),
            BizhubMcpResource(
                "bizhub://platform/system-map",
                "BizHub Platform System Map",
                "Route/API/writer/health/evidence indexes generated from module manifests.",
                mime_type="application/json",
            ),
            BizhubMcpResource(
                "bizhub://platform/manifest-drift",
                "BizHub Module Manifest Drift",
                "Repo-local drift check for module_manifest.v1 route/API/service/table/writer declarations.",
                mime_type="application/json",
            ),
        ]
        return {resource.uri: resource for resource in resources}

    def _build_prompts(self) -> dict[str, BizhubMcpPrompt]:
        prompts = [
            BizhubMcpPrompt(
                name="bizhub-production-diagnosis",
                title="BizHub Production Diagnosis",
                description="Diagnose production issues from rules, current code, live read-only evidence, and formal APIs.",
                template=(
                    "先复述本次边界；先查 git status 和 CURRENT_RULES；"
                    "正式问题必须用 current-contracts、当前代码、ERPNext 官方查账工具/正式 API/部署目录证据，"
                    "不要凭页面印象下结论。只读诊断先不改数据。"
                    "当前单据和账用 erpnext 查账工具只读查；老库是冻住的存档，禁止下载或复制。"
                ),
            ),
            BizhubMcpPrompt(
                name="bizhub-agent-ocr-debug",
                title="BizHub Agent OCR Debug",
                description="Debug group or mail OCR issues without bypassing backend gates.",
                template=(
                    "先看原图、runner raw/meta、context bundle、服务端 gate 和正式表闭合结果。"
                    "模型负责看图和候选事实；服务端负责自动入库安全，不允许绕过 review/apply。"
                ),
            ),
        ]
        return {prompt.name: prompt for prompt in prompts}

    def _tool_context_get_startup_context(self, arguments: dict[str, Any]) -> dict[str, Any]:
        now = datetime.now(ZoneInfo("Asia/Shanghai"))
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "profile": self.profile,
            "surface": self.surface,
            "peer_surface": _peer_surface_pointer(self.surface),
            "repo_root": str(self.repo_root),
            "current_date": now.date().isoformat(),
            "timezone": "Asia/Shanghai",
            "required_first_command": f"git -C {self.repo_root} status --short --branch",
            "rules_to_read": [
                "CURRENT_RULES.md#提交和发布",
                "docs/current-contracts/bizhub-multi-agent-mcp.md",
                "docs/current-contracts/script-index.md",
            ],
            "release_flow": _build_release_flow(self.repo_root),
            "live": _live_paths(),
            "production_boundaries": {
                "runtime_registration": "repo-local stdio MCP; no long-running production MCP service",
                "business_table_writes": "delegated_existing_backend_gate_only",
                "live_db_test_data_policy": (
                    "no_routine_full_download; remote_readonly_or_bounded_redacted_fixture"
                ),
                "resident_ai_record_writes": "archived_read_only; current_attention_uses_numbered_erpnext_todos",
                "production_agent_cutover": "resident-ai record loop active",
                "mcp_role": "context, evidence, convergence, tool delegation, and Resident AI record adapter",
                "canonical_owner_rule": "wrap existing owners; do not duplicate business facts",
                "business_write_ownership": summarize_business_write_ownership(),
            },
            "profile_boundaries": {
                "default_plugin_profile": "live-readonly",
                "current_profile": self.profile,
                "visible_tool_count": len(self._tools),
                "mutating_tools_visible": sorted(name for name, tool in self._tools.items() if not tool.read_only),
                "full_tool_profile": "production-agent/operator",
                "direct_sql_writer_enabled": False,
            },
            "recommended_first_tools": [
                _tool_plan(
                    "platform_query_fact",
                    "先查当前异常与关注待办（current_anomalies_and_attention）；这是只读观察入口，不写库。",
                    arguments={
                        "fact_id": "current_anomalies_and_attention",
                        "params": {},
                        "allow_subprocess": True,
                    },
                ),
                _tool_plan(
                    "agent_get_collaboration_status",
                    "确认 MCP / Resident AI / writer ownership / convergence registry 当前协同状态。",
                    arguments={
                        "allow_subprocess": True,
                        "include_recent": True,
                    },
                ),
                _tool_plan("platform_get_system_map", "需要跨模块定位时，先读当前 route/API/writer/evidence/action guidance 地图。"),
                _tool_plan(
                    "live_read_health",
                    "运营或部署类问题需要 runtime / deploy marker 时先取 health 计划，显式允许后再运行。",
                    arguments={"allow_subprocess": False},
                ),
            ],
            "autonomous_readonly_policy": _autonomous_readonly_policy(),
            "p1_boundaries": {
                "runtime_registration": "repo-local stdio MCP; no long-running production MCP service",
                "business_table_writes": "direct_mcp_sql_forbidden; delegated_existing_backend_gate_allowed",
                "production_agent_cutover": "resident-ai record loop active",
                "mcp_role": "context, evidence, convergence, tool delegation, and Resident AI record adapter",
                "canonical_owner_rule": "wrap existing owners; do not duplicate business facts",
            },
            "tools": sorted(self._tools),
        }

    def _tool_context_get_task_boundary(self, arguments: dict[str, Any]) -> dict[str, Any]:
        prompt = str(arguments.get("prompt") or "")
        lowered = prompt.lower()
        strong_readonly = any(token in lowered for token in ("先不改", "只读", "先别改", "只读排查"))
        live_write = any(token in lowered for token in ("写 live", "写库", "修数据", "补录", "改数据"))
        deploy = any(token in lowered for token in ("部署", "上线", "云主机", "正式机", "正式站"))
        draft = any(token in lowered for token in ("草案", "计划", "先讨论", "设计"))
        if strong_readonly:
            boundary = "diagnosis"
        elif live_write:
            boundary = "operator"
        elif deploy:
            boundary = "deploy"
        elif draft:
            boundary = "draft_only"
        else:
            boundary = "safe_fix_candidate"
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "boundary": boundary,
            "requires_live_backup": boundary == "operator",
            "requires_deploy_dry_run": boundary == "deploy",
            "notes": [
                "Formal conclusions require code, current contracts, ERPNext readonly reads/formal API, or deployment evidence.",
                "Business writes cannot bypass existing gate/review/preview/apply.",
                "Routine diagnosis/testing reads ERPNext with the read-only erpnext tools or uses bounded redacted fixtures; never download the old live DB.",
            ],
        }

    def _tool_docs_search_contracts(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "")
        limit = max(1, min(int(arguments.get("limit") or 8), self.max_search_results))
        rows = _search_text_files(_contract_files(self.repo_root), repo_root=self.repo_root, query=query, limit=limit)
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "query": query,
            "rows": rows,
            "source": "README/CURRENT_RULES/current-contracts/brainmaps",
        }

    def _tool_docs_get_contract(self, arguments: dict[str, Any]) -> dict[str, Any]:
        contract = str(arguments.get("contract") or "").strip()
        max_chars = int(arguments.get("max_chars") or self.max_text_chars)
        if not contract:
            raise BizhubMcpError("missing_contract", "contract is required")
        aliases = {
            "README": "README.md",
            "CURRENT_RULES": "CURRENT_RULES.md",
            "current-rules": "CURRENT_RULES.md",
        }
        if contract in aliases:
            relative = aliases[contract]
        elif "/" in contract:
            relative = contract
        else:
            name = contract if contract.endswith(".md") else f"{contract}.md"
            relative = f"docs/current-contracts/{name}"
        path = _safe_doc_path(self.repo_root, relative)
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "path": _relative_path(path, self.repo_root),
            "text": _read_text(path, limit=max(1000, min(max_chars, self.max_text_chars))),
        }

    def _tool_docs_get_brainmap(self, arguments: dict[str, Any]) -> dict[str, Any]:
        module = str(arguments.get("module") or "").strip()
        max_chars = int(arguments.get("max_chars") or self.max_text_chars)
        if not module:
            raise BizhubMcpError("missing_module", "module is required")
        maps_dir = self.repo_root / "公司数据库脑图" / "maps"
        aliases = {
            "overview": "00-overview.md",
            "growth": "20-growth.md",
            "processing": "30-processing.md",
            "procurement": "40-procurement.md",
            "sales": "50-sales.md",
            "inventory": "60-inventory.md",
            "logistics": "65-logistics.md",
            "ops": "80-ops.md",
        }
        filename = aliases.get(module, module)
        if not filename.endswith(".md"):
            filename = f"{filename}.md"
        path = _safe_doc_path(self.repo_root, f"公司数据库脑图/maps/{filename}")
        if path.parent != maps_dir.resolve():
            raise BizhubMcpError("invalid_brainmap_path", f"invalid brainmap module: {module}")
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "path": _relative_path(path, self.repo_root),
            "text": _read_text(path, limit=max(1000, min(max_chars, self.max_text_chars))),
        }

    def _tool_history_search_project_history(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "")
        limit = max(1, min(int(arguments.get("limit") or 8), self.max_search_results))
        rows = _search_text_files(_history_files(self.repo_root), repo_root=self.repo_root, query=query, limit=limit)
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "query": query,
            "rows": rows,
            "source": "local_project_history_fallback",
            "warning": "Historical evidence only. Do not use this as current live business fact.",
        }

    def _tool_architecture_plan_rule_change(
        self,
        arguments: dict[str, Any],
    ) -> dict[str, Any]:
        paths = [str(item) for item in arguments.get("paths") or [] if str(item)]
        symbols = [str(item) for item in arguments.get("symbols") or [] if str(item)]
        return plan_rule_change(
            self.repo_root,
            profile_id=str(
                arguments.get("profile_id")
                or get_runtime_registry().payload.get("profile_id")
                or ""
            ),
            paths=paths,
            symbols=symbols,
            rule_namespace=(str(arguments.get("rule_namespace") or "").strip() or None),
            business_fact=(str(arguments.get("business_fact") or "").strip() or None),
        )

    def _tool_platform_list_modules(self, arguments: dict[str, Any]) -> dict[str, Any]:
        category = str(arguments.get("category") or "").strip() or None
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "module_manifest_schema_version": "module_manifest.v1",
            "source": "backend/kernel/rule_governance/module_manifest_service.py",
            "category": category,
            "include_details": bool(arguments.get("include_details")),
            "modules": list_module_manifests(
                include_details=bool(arguments.get("include_details")),
                category=category,
            ),
            "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
            "direct_mcp_sql_writer_enabled": False,
            "live_fetch_executed": False,
        }

    def _tool_platform_get_module_manifest(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            manifest = get_module_manifest(str(arguments.get("module_id") or ""))
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "module_manifest": manifest,
            "source": "backend/kernel/rule_governance/module_manifest_service.py",
            "live_fetch_executed": False,
        }

    def _tool_platform_get_system_map(self, _arguments: dict[str, Any]) -> dict[str, Any]:
        payload = build_system_map()
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        payload["source"] = "backend/kernel/rule_governance/module_manifest_service.py"
        payload["live_fetch_executed"] = False
        return payload

    def _tool_platform_query_fact(self, arguments: dict[str, Any]) -> dict[str, Any]:
        fact_id = str(arguments.get("fact_id") or "").strip()
        params = arguments.get("params") or {}
        if not fact_id:
            try:
                facts = list_queryable_facts()
            except BusinessFactQueryError as exc:
                raise BizhubMcpError(exc.code, exc.message) from exc
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "mode": "list",
                "fact_count": len(facts),
                "facts": facts,
                "next_step": (
                    "call platform_query_fact again with one fact_id and its params"
                ),
                "live_fetch_executed": False,
            }
        if not isinstance(params, dict):
            raise BizhubMcpError("invalid_params", "params must be an object")
        unknown_arguments = sorted(
            set(arguments) - {"fact_id", "params", "target", "allow_subprocess"}
        )
        if unknown_arguments:
            raise BizhubMcpError(
                "unknown_arguments",
                f"unsupported arguments for platform_query_fact: {', '.join(unknown_arguments)}",
            )
        target = str(arguments.get("target") or "").strip()
        if not target:
            # An injected session factory identifies a local fixture. The live-facing
            # profiles have none, so their implicit default is the Tencent relay:
            # live-readonly and the production agent must never silently answer from
            # the local dev environment without saying so.
            if (
                self.profile in {"live-readonly", "production-agent"}
                and self._resident_ai_session_factory is None
            ):
                target = "tencent_live"
            else:
                target = "local"
        if target not in {"local", "tencent_live"}:
            raise BizhubMcpError("invalid_target", "target must be local or tencent_live")
        if target == "tencent_live":
            allow_subprocess = bool(arguments.get("allow_subprocess"))
            payload = self._relay_live_host(
                "platform_query_fact",
                {"fact_id": fact_id, "params": params},
                profile="live-readonly",
                surface="data",
                allow_subprocess=allow_subprocess,
                timeout_seconds=180,
                error_code="tencent_fact_query_failed",
                invalid_code="tencent_fact_query_invalid_output",
                planned={
                    "mode": "fact",
                    "fact_id": fact_id,
                    "execute_arguments": {"fact_id": fact_id, "params": params, "target": "tencent_live", "allow_subprocess": True},
                    "read_only": True,
                },
                reject_remote_planned=True,
            )
            if payload.get("status") == "planned":
                return payload
            if str(payload.get("fact_id") or "") != fact_id:
                # 回的必须是问的那条事实，别的工具的输出不能冒充。
                raise BizhubMcpError(
                    "tencent_fact_query_invalid_output",
                    f"remote platform_query_fact answered fact_id={payload.get('fact_id')!r} instead of {fact_id!r}",
                )
            environment = dict(payload.get("environment") or {})
            environment.update({"executed_on": "live_resident_tool_service"})
            payload["environment"] = environment
            return _json_ready(payload)
        session_factory = self._resident_ai_session_factory_or_default()
        environment = {
            "target": "local",
            "session_source": (
                "injected_factory"
                if self._resident_ai_session_factory is not None
                else "native_only"
            ),
            "executed_on": "this_host",
        }

        async def _query() -> dict[str, Any]:
            async with session_factory() as session:
                return await run_fact_query(session, fact_id=fact_id, params=params)

        try:
            payload = self._run_async(_query())
        except BusinessFactQueryError as exc:
            raise BizhubMcpError(exc.code, _fact_query_error_message(exc)) from exc
        return _json_ready(
            {
                "schema_version": TOOL_SCHEMA_VERSION,
                "mode": "fact",
                "environment": environment,
                **payload,
            }
        )

    def _tool_platform_check_manifest_drift(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = self._check_manifest_drift_against_current_source(
                module_id=(str(arguments.get("module_id") or "").strip() or None),
            )
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        return payload

    def _check_manifest_drift_against_current_source(
        self,
        *,
        module_id: str | None = None,
    ) -> dict[str, Any]:
        """Read drift from the working tree as it is right now.

        Web and worker processes compare manifests against the build-time
        Runtime Registry, which cannot change without a restart. An MCP client
        is an Agent that edits the working tree between calls and runs in its
        own stdio process, so the developer-facing drift read asks for the
        working tree explicitly and drops the memoized payloads first.
        """

        reset_module_manifest_source_index_cache()
        return check_module_manifest_drift(
            module_id=module_id,
            repo_root=self.repo_root,
            source="working_tree",
        )

    def _tool_module_explain_metric(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = explain_module_metric(
                str(arguments.get("module_id") or ""),
                str(arguments.get("metric") or ""),
            )
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        return payload

    def _tool_module_get_evidence(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if (relayed := self._relay_to_deployment("module_get_evidence", arguments)) is not None:
            return relayed
        # Dual-surface tool: manifest pointers and readback plans are repository
        # facts, but the bounded preview reads the deployment database.
        on_dev_surface = self.surface == "dev"
        try:
            payload = get_module_evidence(
                str(arguments.get("ref") or ""),
                module_id=(str(arguments.get("module_id") or "").strip() or None),
                include_bounded_preview=(not on_dev_surface) and bool(arguments.get("include_bounded_preview")),
                preview_limit=int(arguments.get("preview_limit") or 3),
            )
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        payload["surface"] = self.surface
        if on_dev_surface:
            payload["bounded_readback_previews"] = DEV_SURFACE_UNAVAILABLE
            payload["live_fetch_executed"] = DEV_SURFACE_UNAVAILABLE
            payload["bounded_preview_executed"] = DEV_SURFACE_UNAVAILABLE
        return payload

    def _tool_module_list_anomalies(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = list_module_anomalies(
                module_id=(str(arguments.get("module_id") or "").strip() or None),
                severity=(str(arguments.get("severity") or "").strip() or None),
            )
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        return payload

    def _tool_module_preview_action(self, arguments: dict[str, Any]) -> dict[str, Any]:
        try:
            payload = preview_module_action(
                str(arguments.get("module_id") or ""),
                arguments.get("action") if isinstance(arguments.get("action"), dict) else {},
            )
        except ModuleManifestError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc
        payload["mcp_schema_version"] = TOOL_SCHEMA_VERSION
        return payload

    def _tool_ops_list_registered_scripts(self, arguments: dict[str, Any]) -> dict[str, Any]:
        category = str(arguments.get("category") or "").strip()
        policy = str(arguments.get("policy") or "").strip()
        status = str(arguments.get("status") or "").strip()
        include_deprecated = bool(arguments.get("include_deprecated"))
        limit = max(1, min(int(arguments.get("limit") or 50), MAX_SCRIPT_LIST_LIMIT))
        offset = max(0, int(arguments.get("offset") or 0))
        items = _load_script_registry(self.repo_root)
        filtered = []
        for item in items:
            if category and str(item.get("category") or "") != category:
                continue
            if policy and str(item.get("policy") or "") != policy:
                continue
            if status and str(item.get("status") or "") != status:
                continue
            if item.get("deprecated", False) and not include_deprecated:
                continue
            filtered.append(item)
        filtered.sort(key=lambda row: (str(row.get("category") or ""), str(row.get("name") or "")))
        rows = [_script_registry_row(item) for item in filtered[offset : offset + limit]]
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "source": "scripts/registry/scripts.json",
            "summary": _script_registry_summary(items),
            "filters": {
                "category": category or None,
                "policy": policy or None,
                "status": status or None,
                "include_deprecated": include_deprecated,
                "limit": limit,
                "offset": offset,
            },
            "total_matching": len(filtered),
            "returned_count": len(rows),
            "rows": rows,
            "mcp_execution_tool": "ops_run_registered_script",
            "new_per_script_mcp_tools": False,
        }

    def _tool_ops_find_related_scripts(self, arguments: dict[str, Any]) -> dict[str, Any]:
        query = str(arguments.get("query") or "")
        if not query.strip():
            raise BizhubMcpError("missing_query", "query is required")
        terms = [term.lower() for term in re.split(r"\s+", query.strip()) if term.strip()]
        limit = max(1, min(int(arguments.get("limit") or 8), self.max_search_results))
        scored: list[tuple[int, dict[str, Any]]] = []
        for item in _load_script_registry(self.repo_root):
            score = _score_script(terms, item)
            if score > 0:
                scored.append((score, item))
        scored.sort(key=lambda pair: (-pair[0], str(pair[1].get("name") or "")))
        rows = []
        for score, item in scored[:limit]:
            row = _script_registry_row(item)
            row["score"] = score
            rows.append(row)
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "query": query,
            "rows": rows,
            "source": "scripts/registry/scripts.json",
        }

    def _tool_ops_get_registered_script(self, arguments: dict[str, Any]) -> dict[str, Any]:
        item = _find_registered_script(self.repo_root, str(arguments.get("script") or ""))
        is_retired_absent = str(item.get("entry_kind") or "") == "retired_absent"
        if is_retired_absent:
            name = str(item.get("name") or "").strip()
            target_dir = str(item.get("target_dir") or "scripts/").strip() or "scripts/"
            path = (self.repo_root / target_dir / name).resolve()
            root = self.repo_root.resolve()
            if root not in (path, *path.parents):
                raise BizhubMcpError("path_outside_repo", f"registered script path is outside repository: {name}")
        else:
            path = _registered_script_path(self.repo_root, item)
        policy = str(item.get("policy") or "")
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "script": item,
            "path": _relative_path(path, self.repo_root),
            "exists": path.is_file(),
            "mutation_policy": policy in SCRIPT_MUTATION_POLICIES,
            "execution_boundary": (
                "retired/disabled script; ops_run_registered_script refuses execution"
                if policy == "legacy_or_disabled"
                else "not MCP-executable; only read_only scripts and module-owned apply_*_decision_pack.py run"
                if not _script_mcp_executable(item)
                else
                "requires production-agent/operator profile and allow_mutation=true"
                if policy in SCRIPT_MUTATION_POLICIES
                else "registered read-only script"
            ),
        }

    def _plan_registered_script(self, arguments: dict[str, Any]) -> _RegisteredScriptPlan:
        """Resolve one registry-declared script invocation without running it.

        Both ``ops_plan_registered_script`` (dev surface) and
        ``ops_run_registered_script`` (data surface) go through this one
        resolution; only the latter enforces the execution gates and executes.
        """

        item = _find_registered_script(self.repo_root, str(arguments.get("script") or ""))
        policy = str(item.get("policy") or "")
        status = str(item.get("status") or "")
        if bool(item.get("deprecated")) or policy == "legacy_or_disabled" or status in SCRIPT_DISABLED_STATUSES:
            raise BizhubMcpError("registered_script_retired", f"registered script is retired/disabled: {item.get('name')}")
        if not _script_mcp_executable(item):
            raise BizhubMcpError(
                "registered_script_not_mcp_executable",
                "only read_only scripts and module-owned apply_*_decision_pack.py are MCP-executable: "
                f"{item.get('name')}",
            )
        is_mutating = policy in SCRIPT_MUTATION_POLICIES
        if "args" in arguments:
            raise BizhubMcpError(
                "registered_script_arbitrary_args_denied",
                "arbitrary args are not accepted; choose a registry-declared typed action",
            )
        action_name = str(arguments.get("action") or "run").strip()
        action_registry = item.get("mcp_actions")
        action_args: list[str] = []
        if action_registry is not None:
            if not isinstance(action_registry, dict) or not isinstance(action_registry.get(action_name), dict):
                raise BizhubMcpError(
                    "registered_script_action_not_allowed",
                    f"registered action is not allowed for {item.get('name')}: {action_name}",
                )
            raw_action_args = action_registry[action_name].get("args") or []
            if not isinstance(raw_action_args, list) or not all(isinstance(arg, str) for arg in raw_action_args):
                raise BizhubMcpError("invalid_registered_script_action", "registry mcp action args must be strings")
            action_args = list(raw_action_args)
        elif action_name != "run":
            raise BizhubMcpError(
                "registered_script_action_not_allowed",
                f"script has no declared MCP action: {action_name}",
            )
        timeout_seconds = max(1, min(int(arguments.get("timeout_seconds") or 120), 900))
        command = _registered_script_command(self.repo_root, item) + action_args
        display_command = [
            _relative_path(Path(part), self.repo_root) if str(part).startswith(str(self.repo_root)) else part
            for part in command
        ]
        return _RegisteredScriptPlan(
            item=item,
            policy=policy,
            action_name=action_name,
            action_registry=action_registry,
            is_mutating=is_mutating,
            command=command,
            display_command=display_command,
            timeout_seconds=timeout_seconds,
        )

    def _tool_ops_plan_registered_script(self, arguments: dict[str, Any]) -> dict[str, Any]:
        plan = self._plan_registered_script(arguments)
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "script": plan.item.get("name"),
            "action": plan.action_name,
            "policy": plan.policy,
            "command": plan.display_command,
            "timeout_seconds": plan.timeout_seconds,
            "business_fact_write_possible": plan.is_mutating,
            "registry_enforced": True,
            "executed": False,
            "execution": {
                "tool": "ops_run_registered_script",
                "surface": "data",
                "typed_actions_declared": isinstance(plan.action_registry, dict),
                "required_profiles": ["operator", "production-agent"] if plan.is_mutating else sorted(VALID_PROFILES),
                "requires_allow_mutation": plan.is_mutating,
            },
        }

    def _tool_ops_run_registered_script(self, arguments: dict[str, Any]) -> dict[str, Any]:
        plan = self._plan_registered_script(arguments)
        if plan.is_mutating:
            if not isinstance(plan.action_registry, dict):
                raise BizhubMcpError(
                    "registered_script_mutation_contract_missing",
                    "mutating scripts are not executable through generic MCP until typed mcp_actions are declared",
                )
            if self.profile not in {"production-agent", "operator"}:
                raise BizhubMcpError(
                    "registered_script_mutation_profile_denied",
                    "live-write/ops registered scripts require production-agent or operator profile",
                )
            if not bool(arguments.get("allow_mutation")):
                raise BizhubMcpError(
                    "registered_script_mutation_not_confirmed",
                    "set allow_mutation=true to run live-write/ops registered scripts",
                )
        completed = subprocess.run(
            plan.command,
            cwd=self.repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=plan.timeout_seconds,
        )
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "script": plan.item.get("name"),
            "action": plan.action_name,
            "policy": plan.policy,
            "status": "success" if completed.returncode == 0 else "failed",
            "returncode": completed.returncode,
            "command": plan.display_command,
            "stdout_excerpt": _truncate(_redact_text(completed.stdout), 8000),
            "stderr_excerpt": _truncate(_redact_text(completed.stderr), 4000),
            "business_fact_write_possible": plan.is_mutating,
            "registry_enforced": True,
        }

    def _tool_agent_get_collaboration_status(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if (relayed := self._relay_to_deployment("agent_get_collaboration_status", arguments)) is not None:
            return relayed
        # Lazy: the operations package pulls optional cryptography through its
        # router dependencies; core module import must stay lightweight.
        from backend.modules.platform.operations.public import (
            AgentConvergenceRegistryError,
            load_agent_convergence_registry,
            summarize_agent_convergence_registry,
        )

        try:
            registry = load_agent_convergence_registry(self.repo_root)
        except AgentConvergenceRegistryError as exc:
            raise BizhubMcpError(exc.code, exc.message) from exc

        summary = summarize_agent_convergence_registry(registry)
        capability_ids = {str(item.get("id") or "") for item in registry.get("capabilities", []) if isinstance(item, dict)}
        required_capabilities = [
            "bizhub_mcp_readonly_context",
            "codex_readonly_workflow_agent_report",
            "group_image_agents_agent_report",
            *label_list_by_kind("mail", "convergence_capability_ids"),
            "director_agent_attention_from_observations",
            "resident_ai_report_publish_loop",
        ]
        missing_capabilities = [item for item in required_capabilities if item not in capability_ids]
        on_dev_surface = self.surface == "dev"
        resident_ai: dict[str, Any] = {
            "observation_source": "erpnext_native_todos",
            "action_log_count": DEV_SURFACE_UNAVAILABLE if on_dev_surface else None,
        }
        if not on_dev_surface:
            # 常驻助手动作已改记 ERPNext【常驻助手】评论：条数从那里数。
            from backend.modules.platform.agent_attention.public import ResidentCommentsUnavailable, read_resident_comments
            from backend.modules.platform.operations.public import ErpClient

            try:
                resident_ai["action_log_count"] = len(ErpClient.office_readback_sync(read_resident_comments()))
            except ResidentCommentsUnavailable as exc:
                resident_ai["action_log_error"] = str(exc)[:300]

        business_delegation_enabled = (
            self.profile in {"production-agent", "operator"}
            and "agent_run_company_tool" in self._tools
        )
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "profile": self.profile,
            "surface": self.surface,
            "production_ready": not missing_capabilities and summary.get("valid") is True,
            "business_fact_write_enabled": business_delegation_enabled,
            "business_fact_auto_write_enabled": business_delegation_enabled,
            "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
            "new_mcp_business_fact_writer_enabled": False,
            "mcp_direct_sql_writer_enabled": False,
            "company_agent_tools_enabled": business_delegation_enabled,
            "raw_shell_executor_enabled": False,
            "mcp_profiles": sorted(VALID_PROFILES),
            "required_capabilities": required_capabilities,
            "missing_capabilities": missing_capabilities,
            "convergence_summary": summary,
            "resident_ai": resident_ai,
            "single_system_boundary": {
                "canonical_report": "agent_report.v1",
                "current_attention_reader": "backend/modules/platform/agent_attention/native_todo_reader.py",
                "director_reader": "read_work_queue() / attention_items",
                "business_writers": "delegate to existing backend review/apply gates only",
            },
            "business_write_ownership": summarize_business_write_ownership(),
        }

    def _tool_agent_list_company_tools(self, _arguments: dict[str, Any]) -> dict[str, Any]:
        slots = mcp_interface_slots()
        if slots.company_tools is None:
            raise BizhubMcpError(
                "mcp_interface_provider_missing",
                "company_tools provider is not registered",
            )
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "tools": slots.company_tools.list_tools(),
            "business_fact_auto_write_enabled": True,
            "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
            "new_mcp_business_fact_writer_enabled": False,
            "mcp_direct_sql_writer_enabled": False,
            "business_write_ownership": summarize_business_write_ownership(),
        }

    def _tool_agent_get_business_write_ownership(self, arguments: dict[str, Any]) -> dict[str, Any]:
        record_type = str(arguments.get("record_type") or "").strip()
        if record_type:
            owner = get_business_write_owner(record_type)
            if owner is None:
                raise BizhubMcpError("unknown_business_record_type", f"unknown business record type: {record_type}")
            owners = [owner.to_dict()]
        else:
            owners = list_business_write_owners()
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "summary": summarize_business_write_ownership(),
            "owners": owners,
            "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
            "mcp_direct_sql_writer_enabled": False,
        }


    def _tool_agent_run_company_tool(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "company_agent_tool_profile_denied",
                "running company agent tools requires production-agent or operator profile",
            )
        tool_name = str(arguments.get("tool_name") or "").strip()
        # 会不会写由登记定：登记里没有业务记录类型的工具只读（如采购付款候选），不要写入许可；认不出的照旧要。
        company_tools = mcp_interface_slots().company_tools
        declared = company_tools.get_tool(tool_name) if company_tools is not None else None
        writes = declared is None or bool(declared.to_dict().get("business_fact_auto_write_enabled", True))
        if writes and not bool(arguments.get("allow_business_write")):
            raise BizhubMcpError(
                "company_agent_business_write_not_confirmed",
                "set allow_business_write=true because company agent tools may write through existing backend gates",
            )
        tool_arguments = arguments.get("arguments") if isinstance(arguments.get("arguments"), dict) else {}
        target = str(arguments.get("target") or "").strip()
        if not target:
            target = (
                "local"
                if self._resident_ai_session_factory is not None
                else "tencent_live"
            )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError(
                "company_agent_target_invalid",
                f"unsupported company agent target: {target}",
            )
        if target == "tencent_live":
            if company_tools is None:
                raise BizhubMcpError(
                    "mcp_interface_provider_missing",
                    "company_tools provider is not registered",
                )
            if declared is None:
                raise BizhubMcpError("unknown_company_agent_tool", "company agent tool is not registered")
            return self._relay_live_host(
                "agent_run_company_tool",
                arguments,
                profile="production-agent",
                allow_subprocess=bool(arguments.get("allow_subprocess")),
                timeout_seconds=900,
                error_code="company_agent_tencent_execution_failed",
                invalid_code="company_agent_tencent_output_invalid",
                force_allow_business_write=True,
                planned={
                    "tool_name": tool_name,
                    "business_fact_write_mode": "business_agent_semantic_typed_owner_preview_apply_readback",
                },
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "company_agent_local_target_denied",
                "local company-agent execution requires an injected test session or the bounded Tencent relay",
            )
        session_factory = self._resident_ai_session_factory_or_default()
        if company_tools is None:
            raise BizhubMcpError(
                "mcp_interface_provider_missing",
                "company_tools provider is not registered",
            )

        async def _run_tool() -> dict[str, Any]:
            async with session_factory() as session:
                try:
                    result = await company_tools.run_tool(
                        db=session,
                        tool_name=tool_name,
                        arguments=tool_arguments,
                    )
                except company_tools.error_type as exc:
                    raise BizhubMcpError(exc.code, exc.message) from exc
                await session.commit()
                return {
                    "schema_version": TOOL_SCHEMA_VERSION,
                    "tool_name": tool_name,
                    "business_fact_auto_write_enabled": bool(result.get("business_fact_auto_write_enabled")),
                    "business_fact_write_mode": "delegate_to_existing_backend_gate_single_writer",
                    "new_mcp_business_fact_writer_enabled": False,
                    "mcp_direct_sql_writer_enabled": False,
                    "business_fact_tables": result.get("business_fact_tables") or [],
                    "result": result,
                }

        payload = _json_ready(self._run_async(_run_tool()))
        payload["target"] = "local"
        return payload

    def _tool_agent_recheck_source_image_fact(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        declared_arguments = frozenset(self._tools["agent_recheck_source_image_fact"].input_schema.get("properties", {}))
        if arguments.get("metadata_only") is True and arguments.get("source_text_only") is True:
            raise BizhubMcpError("source_image_recheck_mode_conflict", "metadata_only and source_text_only are exclusive")
        unknown_arguments = sorted(set(arguments) - declared_arguments)
        if unknown_arguments:
            raise BizhubMcpError(
                "source_image_recheck_unknown_argument",
                "unsupported source image recheck arguments: " + "、".join(unknown_arguments),
            )
        target = str(arguments.get("target") or "tencent_live").strip().casefold()
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError(
                "source_image_recheck_target_invalid",
                f"unsupported source image recheck target: {target}",
            )
        if target == "tencent_live":
            from backend.modules.platform.agent_runtime.public import source_image_recheck_time_limit_seconds

            return self._relay_live_host(
                "agent_recheck_source_image_fact",
                arguments,
                profile="live-readonly",
                surface="data",
                allow_subprocess=bool(arguments.get("allow_subprocess")),
                timeout_seconds=source_image_recheck_time_limit_seconds() + 60,
                error_code="source_image_recheck_tencent_execution_failed",
                invalid_code="source_image_recheck_tencent_output_invalid",
                allowed_keys=declared_arguments,
                reject_remote_planned=True,
                planned={
                    "message_id": int(arguments.get("message_id") or 0),
                    "execute_arguments": {
                        **{key: value for key, value in arguments.items() if key != "allow_subprocess"},
                        "target": "tencent_live",
                        "allow_subprocess": True,
                    },
                    "read_only": True,
                    "note": "Set allow_subprocess=true to run one fresh blind read on the exact live source image.",
                },
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "source_image_recheck_local_target_denied",
                "local source image recheck requires an injected test session or the bounded Tencent relay",
            )
        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.agent_runtime.public import (
                BusinessAgentSourceImageRecheckError,
                read_source_metadata,
                recheck_source_image_fact,
            )

            async with session_factory() as session:
                try:
                    result = await read_source_metadata(
                        session, message_id=int(arguments.get("message_id") or 0),
                    ) if arguments.get("metadata_only") is True else await recheck_source_image_fact(
                        session,
                        message_id=int(arguments.get("message_id") or 0),
                        record_type=str(arguments.get("record_type") or ""),
                        field=str(arguments.get("field") or ""),
                        subject_ref=str(arguments.get("subject_ref") or ""),
                        source_text_only=arguments.get("source_text_only") is True,
                        item_index=(
                            # Raw value on purpose: the service's strict
                            # check must see bool/float/string item_index
                            # instead of a coerced int sneaking through.
                            arguments["item_index"]
                            if arguments.get("item_index") is not None
                            else None
                        ),
                    )
                except BusinessAgentSourceImageRecheckError as exc:
                    raise BizhubMcpError("source_image_recheck_failed", str(exc)) from exc
                await session.rollback()
                return {
                    "schema_version": TOOL_SCHEMA_VERSION,
                    "target": "local",
                    "read_only": True,
                    "database_downloaded": False,
                    "result": result,
                }

        return _json_ready(self._run_async(_execute()))

    def _tool_agent_view_source_images(self, arguments: dict[str, Any]) -> dict[str, Any]:
        # 只给值班台这一面：原图以 MCP 图片内容交给本次值班的模型，不落地、不写日志、不转发。
        if self.surface != "duty-desk" or self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "source_images_surface_denied",
                "original images are returned inline only on the production duty-desk surface",
            )
        declared = frozenset(self._tools["agent_view_source_images"].input_schema.get("properties", {}))
        unknown = sorted(set(arguments) - declared)
        if unknown:
            raise BizhubMcpError("source_images_unknown_argument", "unsupported arguments: " + "、".join(unknown))
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target == "tencent_live":
            if arguments.get("allow_subprocess") is not True:
                raise BizhubMcpError("source_images_remote_read_not_enabled", "set allow_subprocess=true")
            return self._relay_live_host(
                "agent_view_source_images",
                arguments,
                profile="production-agent",
                surface="duty-desk",
                allow_subprocess=True,
                timeout_seconds=180,
                error_code="source_images_tencent_read_failed",
                invalid_code="source_images_tencent_read_failed",
                allowed_keys=frozenset({"message_id", "before", "after"}),
            )
        if target != "local" or (
            self._resident_ai_session_factory is None and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError("source_images_target_denied", "runs on Tencent or on an injected local session")
        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.agent_runtime.public import (
                BusinessAgentSourceImageRecheckError,
                read_source_image_batch,
            )

            async with session_factory() as session:
                try:
                    batch = await read_source_image_batch(
                        session,
                        message_id=arguments.get("message_id"),
                        before=arguments.get("before", 8),
                        after=arguments.get("after", 8),
                    )
                except BusinessAgentSourceImageRecheckError as exc:
                    raise BizhubMcpError("source_images_read_failed", str(exc)) from exc
                await session.rollback()
            images = separate_source_images(batch)
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "target": "local",
                "read_only": True,
                **batch,
                MCP_IMAGE_CONTENT_KEY: images,
            }

        return self._run_async(_execute())

    def _tool_agent_continue_answered_review(
        self, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "answered_review_profile_denied",
                "answered Review execution requires production-agent or operator profile",
            )
        mode = arguments.get("mode", "apply")
        if mode not in {"apply", "preview"}:
            raise BizhubMcpError("answered_review_mode_invalid", "mode must be preview or apply")
        preview_only = mode == "preview"
        if not preview_only and not bool(arguments.get("allow_business_write")):
            raise BizhubMcpError(
                "answered_review_business_write_not_confirmed",
                "set allow_business_write=true for the exact answered Review",
            )
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError(
                "answered_review_target_invalid",
                f"unsupported answered Review target: {target}",
            )
        if target == "tencent_live":
            return self._relay_live_host(
                "agent_continue_answered_review",
                arguments,
                profile="production-agent",
                allow_subprocess=bool(arguments.get("allow_subprocess")),
                timeout_seconds=300,
                error_code="answered_review_tencent_execution_failed",
                invalid_code="answered_review_tencent_output_invalid",
                force_allow_business_write=not preview_only,
                planned={
                    "review_id": int(arguments.get("review_id") or 0),
                    "source_message_id": int(arguments.get("source_message_id") or 0),
                    "business_fact_write_mode": "existing_review_owner_preview_apply_readback",
                },
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "answered_review_local_target_denied",
                "local answered-Review execution requires an injected test session or the bounded Tencent relay",
            )

        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.agent_runtime.public import (
                AnsweredReviewExecutionError,
                run_answered_wechat_review_transaction,
            )

            try:
                result = await run_answered_wechat_review_transaction(
                    session_factory,
                    event_key=str(arguments.get("event_key") or ""),
                    review_id=int(arguments.get("review_id") or 0),
                    source_message_id=int(arguments.get("source_message_id") or 0),
                    answer_id=str(arguments.get("answer_id") or ""),
                    answer_text=str(arguments.get("answer_text") or ""),
                    resolution=arguments.get("resolution") if isinstance(arguments.get("resolution"), dict) else {},
                    mode=mode,
                    inventory_provider=mcp_interface_slots().answered_review_inventory,
                    refresh_presentations=refresh_wechat_presentations_for_sources_safely,
                )
            except AnsweredReviewExecutionError as exc:
                raise BizhubMcpError(exc.code, exc.message) from exc
            if preview_only:
                return {
                    "schema_version": TOOL_SCHEMA_VERSION,
                    "target": "local",
                    "read_only": True,
                    "result": result,
                }
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "target": "local",
                "business_fact_write_mode": "existing_review_owner_preview_apply_readback",
                "mcp_direct_sql_writer_enabled": False,
                "result": result,
            }

        return _json_ready(self._run_async(_execute()))

    def _tool_duty_board(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError("duty_board_profile_denied", "the duty board requires production-agent or operator profile")
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target == "tencent_live":
            return self._relay_live_host(
                "duty_board",
                arguments,
                profile="production-agent",
                allow_subprocess=arguments.get("allow_subprocess") is True,
                timeout_seconds=300,
                error_code="duty_board_tencent_execution_failed",
                force_allow_business_write=True,
                planned={"action": str(arguments.get("action") or "")},
            )
        if target != "local" or (
            self._resident_ai_session_factory is None and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError("duty_board_target_denied", "duty board runs on Tencent or on an injected local session")
        session_factory = self._resident_ai_session_factory_or_default()
        options = {key: value for key, value in arguments.items()
                   if key not in {"target", "allow_subprocess", "allow_business_write", "action"}}

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.message_operations.public import call_duty_board

            async with session_factory() as session:
                try:
                    result = await call_duty_board(session, action=str(arguments.get("action") or ""), **options)
                except (ValueError, LookupError, PermissionError, KeyError) as exc:
                    await session.rollback()
                    raise BizhubMcpError("duty_board_rejected", str(exc)) from exc
            return {"schema_version": TOOL_SCHEMA_VERSION, "target": "local", "result": result}

        return _json_ready(self._run_async(_execute()))

    def _tool_agent_relay_owner_correction(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "owner_correction_relay_profile_denied",
                "relaying the owner's correction requires production-agent or operator profile",
            )
        mode = str(arguments.get("mode") or "")
        if mode not in {"preview", "apply"}:
            raise BizhubMcpError("owner_correction_relay_mode_invalid", "mode must be preview or apply")
        if mode == "apply" and arguments.get("allow_business_write") is not True:
            raise BizhubMcpError(
                "owner_correction_relay_write_not_confirmed",
                "set allow_business_write=true to apply the owner's explicit correction",
            )
        if not str(arguments.get("owner_quote") or "").strip():
            raise BizhubMcpError(
                "owner_correction_relay_quote_missing",
                "owner_quote must carry the owner's own words, or with evidence_message_ids / evidence_mail_ids your finding",
            )
        if mode == "apply" and not str(arguments.get("expected_preview_hash") or "").strip():
            raise BizhubMcpError(
                "owner_correction_relay_preview_required",
                "run mode=preview first and pass its preview_hash as expected_preview_hash",
            )
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError("owner_correction_relay_target_invalid", f"unsupported target: {target}")
        if target == "tencent_live":
            return self._relay_live_host(
                "agent_relay_owner_correction",
                arguments,
                profile="production-agent",
                allow_subprocess=arguments.get("allow_subprocess") is True,
                timeout_seconds=300,
                error_code="owner_correction_relay_tencent_execution_failed",
                force_allow_business_write=True,
                planned={"dataset_key": str(arguments.get("dataset_key") or ""), "row_key": str(arguments.get("row_key") or ""), "mode": mode},
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "owner_correction_relay_local_target_denied",
                "local relay requires an injected test session or the bounded Tencent relay",
            )
        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.evidence.public import (
                BusinessEditError,
                run_owner_correction_relay,
            )

            try:
                result = await run_owner_correction_relay(
                    session_factory,
                    dataset_key=str(arguments.get("dataset_key") or ""),
                    row_key=str(arguments.get("row_key") or ""),
                    patch=dict(arguments.get("patch") or {}),
                    expected_original=dict(arguments.get("expected_original") or {}),
                    owner_quote=str(arguments.get("owner_quote") or ""),
                    relay_agent=str(arguments.get("relay_agent") or ""),
                    relay_session_ref=str(arguments.get("relay_session_ref") or "") or None,
                    mode=mode,
                    expected_preview_hash=str(arguments.get("expected_preview_hash") or "") or None,
                    acknowledge_warnings=arguments.get("acknowledge_warnings") is True,
                    void=arguments.get("void") is True,
                    create=arguments.get("create") is True,
                    replace=arguments.get("replace") is True,
                    use_current_names=arguments.get("current_names") is True,
                    evidence_message_ids=list(arguments.get("evidence_message_ids") or []),
                    evidence_mail_ids=list(arguments.get("evidence_mail_ids") or []),
                    requested_by=str(arguments.get("requested_by") or "") or None,
                )
            except BusinessEditError as exc:
                raise BizhubMcpError(f"owner_correction_relay_{exc.code}", str(exc)) from exc
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "target": "local",
                "authority_write_mode": "canonical_business_edit_owner",
                "business_fact_write_enabled": mode == "apply",
                "mcp_direct_sql_writer_enabled": False,
                "result": result,
            }

        return _json_ready(self._run_async(_execute()))

    def _tool_agent_list_correction_datasets(self, arguments: dict[str, Any]) -> dict[str, Any]:
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError("correction_datasets_target_invalid", f"unsupported target: {target}")
        wanted = str(arguments.get("dataset_key") or "").strip()
        if target == "tencent_live":
            return self._relay_live_host(
                "agent_list_correction_datasets",
                {"dataset_key": wanted} if wanted else {},
                profile="production-agent",
                allow_subprocess=arguments.get("allow_subprocess") is True,
                timeout_seconds=300,
                error_code="correction_datasets_tencent_execution_failed",
                planned={"dataset_key": wanted},
            )
        from backend.modules.platform.evidence.public import edit_dataset_specs

        datasets = []
        for key, spec in sorted(edit_dataset_specs().items()):
            if wanted and key != wanted:
                continue
            create_fields = (spec.create_fields or spec.allowed_fields) if spec.owner_create is not None else frozenset()
            datasets.append({
                "dataset_key": key,
                "label_zh": spec.label_zh or key,
                "row_key": f"{spec.row_prefix}:<row id>",
                "written_by": "owner_record",
                "can_edit": spec.owner_edit is not None,
                "can_void": spec.owner_void is not None,
                "can_replace": spec.owner_replace is not None,
                "replace_fields": dict(spec.replace_fields),
                "can_create": bool(create_fields),
                "fields": [
                    {"field": name, "label_zh": spec.field_labels_zh.get(name, ""),
                     "kind": spec.field_kinds.get(name, "text"), "required": name in spec.required_fields,
                     "for_create": name in create_fields,
                     "required_for_create": name in create_fields and (
                         name in spec.required_fields or name in spec.create_required_fields),
                     **({"cannot_change": spec.field_exceptions[name]} if name in spec.field_exceptions else {})}
                    for name in sorted(spec.allowed_fields | spec.create_fields | set(spec.field_exceptions))
                ],
                "write_permissions": list(spec.write_permissions),
                "effect": spec.risk_label,
                "hint": spec.agent_hint,
            })
        if wanted and not datasets:
            raise BizhubMcpError("correction_dataset_unknown", f"not a registered edit dataset: {wanted}")
        return {
            "schema_version": TOOL_SCHEMA_VERSION,
            "target": "local",
            "source": "edit dataset registration (the unified correction entry's own list)",
            "write_tool": "agent_relay_owner_correction",
            # 写入口对每一种动作的依据要求（入口本身就这样核对，这里只照实写出来）。
            "basis_rule": {
                "edit": "所有者原话，或你自己重看过的来源消息号（owner_quote 写一句核对结论）",
                "void": "所有者原话，或你自己重看过的来源消息号；can_void 为 false 的（如主数据）不能作废",
                "create": "所有者原话，或你自己重看过的来源消息号；同样内容重放认作同一笔，不会记两次",
            },
            "business_fact_write_enabled": False,
            "dataset_count": len(datasets),
            "datasets": datasets,
        }

    def _tool_agent_relay_owner_workbench_entry(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "workbench_entry_relay_profile_denied",
                "relaying the owner's missing entry requires production-agent or operator profile",
            )
        mode = str(arguments.get("mode") or "")
        if mode not in {"preview", "apply"}:
            raise BizhubMcpError("workbench_entry_relay_mode_invalid", "mode must be preview or apply")
        if mode == "apply" and arguments.get("allow_business_write") is not True:
            raise BizhubMcpError(
                "workbench_entry_relay_write_not_confirmed",
                "set allow_business_write=true to book the owner's explicit entry",
            )
        if not str(arguments.get("owner_quote") or "").strip():
            raise BizhubMcpError(
                "workbench_entry_relay_quote_missing",
                "owner_quote must carry the basis: the owner's words, the request's content, or your finding",
            )
        if mode == "apply" and not str(arguments.get("expected_preview_hash") or "").strip():
            raise BizhubMcpError(
                "workbench_entry_relay_preview_required",
                "run mode=preview first and pass its preview_hash as expected_preview_hash",
            )
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError("workbench_entry_relay_target_invalid", f"unsupported target: {target}")
        if target == "tencent_live":
            return self._relay_live_host(
                "agent_relay_owner_workbench_entry",
                arguments,
                profile="production-agent",
                allow_subprocess=arguments.get("allow_subprocess") is True,
                timeout_seconds=300,
                error_code="workbench_entry_relay_tencent_execution_failed",
                force_allow_business_write=True,
                planned={"message_id": arguments.get("message_id"),
                         "record_type": str(arguments.get("record_type") or ""), "mode": mode},
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "workbench_entry_relay_local_target_denied",
                "local relay requires an injected test session or the bounded Tencent relay",
            )
        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.source_ingress.public import (
                WorkbenchEntryRelayError,
                run_owner_workbench_entry_relay,
            )

            try:
                result = await run_owner_workbench_entry_relay(
                    session_factory,
                    message_id=int(arguments.get("message_id") or 0),
                    record_type=str(arguments.get("record_type") or ""),
                    payload=dict(arguments.get("payload") or {}),
                    owner_quote=str(arguments.get("owner_quote") or ""),
                    relay_agent=str(arguments.get("relay_agent") or ""),
                    relay_session_ref=str(arguments.get("relay_session_ref") or "") or None,
                    mode=mode,
                    expected_preview_hash=str(arguments.get("expected_preview_hash") or "") or None,
                    requested_by=str(arguments.get("requested_by") or "") or None,
                    evidence_message_ids=list(arguments.get("evidence_message_ids") or []),
                )
            except WorkbenchEntryRelayError as exc:
                raise BizhubMcpError(f"workbench_entry_relay_{exc.code}", str(exc)) from exc
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "target": "local",
                "authority_write_mode": "canonical_workbench_review_owner",
                "business_fact_write_enabled": mode == "apply",
                "mcp_direct_sql_writer_enabled": False,
                "result": result,
            }

        return _json_ready(self._run_async(_execute()))

    def _tool_agent_relay_owner_work_item_action(self, arguments: dict[str, Any]) -> dict[str, Any]:
        if self.profile not in {"production-agent", "operator"}:
            raise BizhubMcpError(
                "work_item_action_relay_profile_denied",
                "relaying the owner's todo choice requires production-agent or operator profile",
            )
        mode = str(arguments.get("mode") or "")
        if mode not in {"preview", "apply"}:
            raise BizhubMcpError("work_item_action_relay_mode_invalid", "mode must be preview or apply")
        if mode == "apply" and arguments.get("allow_business_write") is not True:
            raise BizhubMcpError(
                "work_item_action_relay_write_not_confirmed",
                "set allow_business_write=true to apply the owner's explicit choice",
            )
        if not str(arguments.get("owner_quote") or "").strip() or not str(arguments.get("relay_agent") or "").strip():
            raise BizhubMcpError(
                "work_item_action_relay_quote_missing",
                "owner_quote and relay_agent must name the owner's own words and this agent",
            )
        if mode == "apply" and not str(arguments.get("expected_preview_hash") or "").strip():
            raise BizhubMcpError(
                "work_item_action_relay_preview_required",
                "run mode=preview first and pass its preview_hash as expected_preview_hash",
            )
        target = str(arguments.get("target") or "").strip() or (
            "local" if self._resident_ai_session_factory is not None else "tencent_live"
        )
        if target not in {"tencent_live", "local"}:
            raise BizhubMcpError("work_item_action_relay_target_invalid", f"unsupported target: {target}")
        if target == "tencent_live":
            return self._relay_live_host(
                "agent_relay_owner_work_item_action",
                arguments,
                profile="production-agent",
                allow_subprocess=arguments.get("allow_subprocess") is True,
                timeout_seconds=300,
                error_code="work_item_action_relay_tencent_execution_failed",
                force_allow_business_write=True,
                planned={"item_key": str(arguments.get("item_key") or ""),
                         "action_id": str(arguments.get("action_id") or ""), "mode": mode},
            )
        if (
            self._resident_ai_session_factory is None
            and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1"
        ):
            raise BizhubMcpError(
                "work_item_action_relay_local_target_denied",
                "local relay requires an injected test session or the bounded Tencent relay",
            )
        session_factory = self._resident_ai_session_factory_or_default()

        async def _execute() -> dict[str, Any]:
            from backend.modules.platform.agent_runtime.public import (
                WorkItemActionError,
                run_owner_work_item_action_relay,
            )

            try:
                result = await run_owner_work_item_action_relay(
                    session_factory,
                    item_key=str(arguments.get("item_key") or ""),
                    action_id=str(arguments.get("action_id") or ""),
                    note=arguments.get("note"),
                    mode=mode,
                    owner_quote=str(arguments.get("owner_quote") or ""),
                    relay_agent=str(arguments.get("relay_agent") or ""),
                    relay_session_ref=str(arguments.get("relay_session_ref") or "") or None,
                    expected_preview_hash=str(arguments.get("expected_preview_hash") or "") or None,
                    requested_by=str(arguments.get("requested_by") or "") or None,
                )
            except WorkItemActionError as exc:
                raise BizhubMcpError(f"work_item_action_relay_{exc.code}", exc.message) from exc
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "target": "local",
                "authority_write_mode": "work_item_action_owner",
                "business_fact_write_enabled": mode == "apply",
                "mcp_direct_sql_writer_enabled": False,
                "result": result,
            }

        return _json_ready(self._run_async(_execute()))

    def _tool_live_read_message_image_metadata(self, arguments: dict[str, Any]) -> dict[str, Any]:
        from backend.modules.platform.evidence.public import MediaInspectionError
        from backend.modules.platform.source_ingress.public import inspect_message_image_metadata

        if set(arguments) - {"message_id", "index", "target", "allow_subprocess"}:
            raise BizhubMcpError("unknown_arguments", "only message_id/index/target/allow_subprocess are supported")
        message_id, index = arguments.get("message_id"), arguments.get("index", 0)
        if type(message_id) is not int or not 1 <= message_id <= 2**31 - 1:
            raise BizhubMcpError("media_message_id_invalid", "message_id must be a positive integer")
        if type(index) is not int or not 0 <= index < 24:
            raise BizhubMcpError("media_index_invalid", "index must be between 0 and 23")
        target = arguments.get("target", (
            "local" if self._resident_ai_session_factory is not None or self.profile == "local-dev" else "tencent_live"))
        if not isinstance(target, str) or target not in {"local", "tencent_live"}:
            raise BizhubMcpError("invalid_target", "target must be local or tencent_live")
        if target == "tencent_live":
            if arguments.get("allow_subprocess") is not True:
                raise BizhubMcpError("media_remote_read_not_enabled", "set allow_subprocess=true for the formal Tencent read")
            public_errors = {
                "media_too_large", "media_read_timeout", "media_changed_during_read",
                "media_original_integrity_mismatch", "media_path_rejected",
                "media_path_unreadable_or_rejected", "media_not_regular_file",
                "media_index_not_found", "media_message_not_found", "media_reference_invalid",
                "media_reference_too_large", "media_manifest_invalid", "media_manifest_unreadable",
                "media_manifest_too_large", "media_manifest_not_regular_file", "media_manifest_ambiguous",
            }
            try:
                payload = relay_tencent_tool(
                    "live_read_message_image_metadata", {"message_id": message_id, "index": index},
                    profile="live-readonly", surface="data", cwd=self.repo_root, allow_subprocess=True,
                    timeout_seconds=45, error_code="media_remote_read_failed", invalid_code="media_remote_output_invalid",
                )
            except BizhubMcpError as exc:
                if exc.code == "media_remote_output_invalid":
                    raise BizhubMcpError(exc.code, "invalid metadata projection") from None
                # 只放行这几种公开的错误码；线上那头的报错原文、路径、凭据一律不回显。
                try:
                    failure = json.loads(exc.message)
                except (TypeError, ValueError):
                    failure = {}
                if isinstance(failure, dict) and isinstance(failure.get("error"), str) and failure["error"] in public_errors:
                    raise BizhubMcpError(failure["error"], failure["error"]) from None
                raise BizhubMcpError("media_remote_read_failed", "formal live metadata read failed") from None
            except (OSError, subprocess.SubprocessError):
                raise BizhubMcpError("media_remote_read_failed", "formal live metadata read failed") from None
            payload = {key: value for key, value in payload.items() if key not in {"target", "database_downloaded"}}
            if not isinstance(payload, dict) or set(payload) != {"exists", "is_original", "size", "sha256"}:
                raise BizhubMcpError("media_remote_output_invalid", "invalid metadata projection")
            if (type(payload["exists"]) is not bool
                    or (payload["is_original"] is not None and type(payload["is_original"]) is not bool)
                    or (payload["exists"] and (type(payload["size"]) is not int
                        or not 0 <= payload["size"] <= 32 * 1024 * 1024
                        or not isinstance(payload["sha256"], str)
                        or not re.fullmatch(r"[0-9a-f]{64}", payload["sha256"])))
                    or (not payload["exists"] and any(payload[k] is not None
                                                     for k in ("is_original", "size", "sha256")))):
                raise BizhubMcpError("media_remote_output_invalid", "invalid metadata projection")
            return payload

        if self._resident_ai_session_factory is None and os.environ.get("BIZHUB_MCP_LOCAL_TARGET_ALLOWED") != "1":
            raise BizhubMcpError("media_local_target_denied", "local metadata requires an injected test session or the bounded Tencent relay")
        factory = self._resident_ai_session_factory_or_default()
        async def read():
            async with factory() as session:
                return await inspect_message_image_metadata(session, message_id=message_id, index=index)
        try:
            return self._run_async(read())
        except MediaInspectionError as exc:
            raise BizhubMcpError(str(exc), str(exc)) from None

    def _tool_live_read_health(self, arguments: dict[str, Any]) -> dict[str, Any]:
        host, root = live_read_target()
        allow_subprocess = bool(arguments.get("allow_subprocess"))
        remote_command = (
            "set -eu; "
            f"set -a; . {root}/live.env; set +a; "
            f"cd {root}/repo; "
            f"{root}/.venv/bin/python "
            "scripts/check_tencent_live_runtime_health.py "
            f"--backend-root {root} "
            f"--repo-root {root}/repo --json"
        )
        command = ["ssh", host, remote_command]
        if not allow_subprocess:
            return {
                "schema_version": TOOL_SCHEMA_VERSION,
                "status": "planned",
                "command": command,
                "read_only": True,
                "note": (
                    "Set allow_subprocess=true to read runtime health and the canonical deployment marker map; "
                    "do not guess marker filenames under the backend root."
                ),
            }
        completed = subprocess.run(
            command,
            cwd=self.repo_root,
            stdin=subprocess.DEVNULL,
            capture_output=True,
            text=True,
            check=False,
            timeout=120,
        )
        payload: dict[str, Any] = {
            "schema_version": TOOL_SCHEMA_VERSION,
            "status": "success" if completed.returncode == 0 else "failed",
            "returncode": completed.returncode,
            "stdout_excerpt": _truncate(completed.stdout, min(2500, self.max_text_chars)),
            "stderr_excerpt": _truncate(completed.stderr, min(1000, self.max_text_chars)),
            "read_only": True,
        }
        try:
            payload["json"] = json.loads(completed.stdout)
        except json.JSONDecodeError:
            pass
        return payload
