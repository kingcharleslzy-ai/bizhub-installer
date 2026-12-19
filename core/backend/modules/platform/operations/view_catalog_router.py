"""Read-only view catalog for the management client and the director.

The catalog is a build-time generated artifact (metadata only). Authorization
is computed here per request with the same any-of permission judgment the
management route guard uses; the static file itself never grants access.
"""

from __future__ import annotations

import asyncio
from copy import deepcopy
import hashlib
import json
import logging
import re
import time
from collections.abc import Mapping
from datetime import datetime
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy.ext.asyncio import AsyncSession

from backend.architecture.profile_registry import get_runtime_registry
from backend.config import settings
from backend.modules.platform.agent_attention.public import get_business_history_session
from backend.routers.auth import (
    ERPNEXT_CSRF_HEADER,
    KNOWN_PERMISSIONS,
    authorize_management_permissions,
    current_authenticated_actor,
    current_person_erpnext_headers,
    require_auth,
)

logger = logging.getLogger(__name__)

router = APIRouter(prefix="/api/supervisor", tags=["supervisor"])

# mtime-keyed in-memory cache so push-to-talk and view checks do not re-read and
# parse multi-thousand-line generated JSON artifacts from disk on every press.
_JSON_FILE_CACHE: dict[str, tuple[tuple[int, int], dict[str, Any]]] = {}


def _load_cached_json(path: Path) -> dict[str, Any]:
    key = str(path)
    try:
        stat_result = path.stat()
        stamp = (stat_result.st_mtime_ns, stat_result.st_size)
        cached = _JSON_FILE_CACHE.get(key)
        if cached is not None and cached[0] == stamp:
            return cached[1]
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError):
        _JSON_FILE_CACHE.pop(key, None)
        raise
    _JSON_FILE_CACHE[key] = (stamp, payload)
    return payload


def load_view_catalog() -> dict[str, Any]:
    registry = get_runtime_registry()
    profile_id = str(registry.payload["profile_id"])
    path = registry.repo_root / f"backend/generated/{profile_id}_view_catalog.v1.json"
    # 登记了管理端的配置必须能读到自己的目录；没登记的（通用档）随底座包带目录就照读，
    # 只交付公开演示小后端、没带目录时才是空目录（页面取数合同 #4271：通用版总管也要认得页面）。
    if (
        "management_web" not in registry.payload["assembly"]["frontend_build_entries"]
        and not path.is_file()
    ):
        return {
            "schema_version": "bizhub.view-catalog.v1", "profile_id": profile_id,
            "catalog_version": hashlib.sha256(b"[]").hexdigest()[:16],
            "views": [], "pinyin_initials": {}, "voice_hotwords": [],
        }
    try:
        return _load_cached_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("View catalog load failed: path=%s exception=%s", path, type(exc).__name__)
        raise HTTPException(status_code=503, detail="视图目录不可用") from exc


def load_column_dictionary() -> dict[str, Any] | None:
    """The Profile's generated column display dictionary; None when unreadable
    (tables then keep the tool's own field names)."""

    registry = get_runtime_registry()
    profile_id = str(registry.payload["profile_id"])
    path = registry.repo_root / f"backend/generated/{profile_id}_column_dictionary.v1.json"
    try:
        return _load_cached_json(path)
    except (OSError, json.JSONDecodeError) as exc:
        logger.warning("Column dictionary load failed: path=%s exception=%s", path, type(exc).__name__)
        return None


def view_visible(claims: dict[str, object], required_permissions: list[str]) -> bool:
    """A view without a route permission is visible to every management login.

    录单账号例外：只看标了录入权限的页（默认全拒，事项 #220 方案 1.3），其余页一律不给。"""

    if claims.get("role") == "entry":
        return "entry.write" in required_permissions
    if not required_permissions:
        return True
    try:
        authorize_management_permissions(claims, *required_permissions)
    except HTTPException:
        return False
    return True


_SOURCE_PARAM_REF_RE = re.compile(r"\$param\.([a-z][a-z0-9_]*)")
_SOURCE_PARAM_SHAPES = {"month": re.compile(r"\d{4}-\d{2}"), "date": re.compile(r"\d{4}-\d{2}-\d{2}")}


def _source_param_value(param: Mapping[str, Any], raw: Any) -> Any:
    label = str(param.get("label") or param.get("name"))
    kind = str(param.get("type") or "")
    if kind == "list":
        # 一串名字：收列表或 JSON 列表文字，每项照原文去空白；和页面一样整串填进 ``in``／多选筛选。
        items = json.loads(raw) if isinstance(raw, str) and raw.strip().startswith("[") else raw
        if isinstance(items, str):
            items = [items]
        if not isinstance(items, (list, tuple)) or len(items) > 500 or not all(isinstance(item, str) for item in items):
            raise ValueError(f"「{label}」要填一串名字（最多 500 个）")
        return [item.strip()[:140] for item in items if item.strip()]
    if kind == "int":
        text = str(raw).strip()
        if isinstance(raw, bool) or not re.fullmatch(r"-?\d{1,9}", text):
            raise ValueError(f"「{label}」要填整数")
        return int(text)
    text = str(raw).strip()[:120]
    if kind in _SOURCE_PARAM_SHAPES and not _SOURCE_PARAM_SHAPES[kind].fullmatch(text):
        raise ValueError(f"「{label}」的写法不对，照 {'2026-01' if kind == 'month' else '2026-01-31'} 这样写")
    if kind == "enum" and text not in [str(item) for item in param.get("values") or ()]:
        raise ValueError(f"「{label}」只能是：{'、'.join(str(item) for item in param.get('values') or ())}")
    return text


_MISSING = object()


def _fill_source_value(value: Any, values: Mapping[str, Any], variables: Mapping[str, Any]) -> Any:
    """把登记里的一个值换成实际值；里面用到的可选参数没给就回 ``_MISSING``，调用方整项不传。"""
    if isinstance(value, list):
        filled = [_fill_source_value(item, values, variables) for item in value]
        return _MISSING if any(item is _MISSING for item in filled) else filled
    if not isinstance(value, str):
        return value
    if value in variables:
        return variables[value]
    whole = _SOURCE_PARAM_REF_RE.fullmatch(value)
    if whole:
        return values.get(whole.group(1), _MISSING)
    names = _SOURCE_PARAM_REF_RE.findall(value)
    if any(name not in values for name in names):
        return _MISSING
    return _SOURCE_PARAM_REF_RE.sub(lambda match: str(values[match.group(1)]), value)


def resolve_view_source(
    view: Mapping[str, Any], source_id: str, params: Mapping[str, Any], *, company: str, user: str | None = None,
) -> dict[str, Any]:
    """把页面登记的一条来源（视图目录 ``sources``）和传入的参数，变成 Frappe 官方读法的参数。

    回 ``kind``：``report`` 是读报表方法的参数；``list`` 是读单据列表接口的参数（单据、栏位、筛选、排序、条数）。

    为什么（所有者 12-12 页面取数合同，#4271）：页面和总管读同一份登记，同一个人同一组条件拿到同一个数。
    这里不做任何计算，只做三件事：只认登记过的参数、核对写法、把变量换成值（公司取已验证身份，
    年份取站点业务日，``$user`` 取本次请求已验证的 ERPNext 账号——录入页“我的草稿”按它筛，事项 #220）。写法不对或没登记一律 ``ValueError``，说给人听的话写在异常里。
    网页那头的同一套换法在 ``frontend/src/erpnext/documents.ts`` 的 ``viewSourceCall``，两边改要一起改。
    """

    source = next((item for item in view.get("sources") or () if item.get("id") == source_id), None)
    if source is None:
        raise ValueError(f"页面「{view.get('title')}」没有登记来源「{source_id}」")
    declared = {str(item["name"]): item for item in source.get("params") or ()}
    unknown = sorted(set(params) - set(declared))
    if unknown:
        raise ValueError(f"这条来源不认这些条件：{'、'.join(unknown)}；能用的是：{'、'.join(declared) or '无'}")
    today = datetime.now(ZoneInfo(settings.business_timezone))
    if user is None:
        actor = current_authenticated_actor() or ""
        user = actor.split(":", 1)[1] if actor.startswith("management:") else ""
    variables = {"$company": company, "$this_year": today.year, "$today": today.date().isoformat(), "$user": user}
    values: dict[str, Any] = {}
    for name, param in declared.items():
        raw = params.get(name)
        if raw is None or raw == "":
            raw = variables.get(param["default"], param["default"]) if "default" in param else None
        if param.get("type") == "check":
            # 勾选项：勾了传 true，没勾整项不传，和页面的传法一致。
            if raw is True or str(raw).strip().lower() in {"1", "true"}:
                values[name] = True
            continue
        if raw is None or raw == "":
            if param.get("required"):
                raise ValueError(f"还缺「{param.get('label') or name}」")
            continue
        value = _source_param_value(param, raw)
        if value == []:
            if param.get("required"):
                raise ValueError(f"还缺「{param.get('label') or name}」")
            continue
        values[name] = value
    filters: dict[str, Any] = {}
    for key, value in (source.get("filters") or {}).items():
        filled = _fill_source_value(value, values, variables)
        # 没给的可选条件整项不传，和页面一样留给报表或列表自己的默认。
        if filled is not _MISSING:
            filters[str(key)] = filled
    if source.get("kind") == "list":
        args: dict[str, Any] = {
            "doctype": str(source["doctype"]), "fields": source["fields"], "filters": filters, "limit": int(source["limit"]),
        }
        if source.get("order_by"):
            args["order_by"] = str(source["order_by"])
        if source.get("group_by"):
            args["group_by"] = str(source["group_by"])
        or_filters = []
        for doctype, field, operator, value in source.get("or_filters") or ():
            filled = _fill_source_value(value, values, variables)
            if filled is not _MISSING:
                or_filters.append([doctype, field, operator, filled])
        if or_filters:
            args["or_filters"] = or_filters
        return {"kind": "list", "args": args}
    # 页面读报表时公司总是排在筛选的第一个（frontend/src/erpnext/documents.ts 的 useReport），这里照样排。
    # 为什么：预先算好的报表按“本人＋筛选原文”找算好的那份，键的先后不一样就找不到，只能现场重算。
    return {
        "kind": "report",
        "method": "frappe.desk.query_report.run",
        "args": {"report_name": str(source["report_name"]), "filters": {"company": company, **filters}},
    }


@router.get("/views")
async def get_supervisor_views(claims: dict[str, object] = Depends(require_auth)) -> dict[str, Any]:
    base_catalog = load_view_catalog()
    pack, pack_ok = await _read_session_profile_pack_with_status(claims)
    catalog = project_view_catalog(base_catalog, pack, site=str(settings.erpnext_site or "").strip())
    from .voice_asr_router import voice_enabled

    return {
        "catalog_version": catalog["catalog_version"],
        # 新版右侧总管边栏与 ⌘K 搜索始终可用；保留字段名兼容旧前端探测。
        "director_dock_enabled": bool(settings.director_dock_enabled),
        # ...and its push-to-talk microphone only when this is on.
        "director_voice_enabled": voice_enabled(),
        "profile_pack_loaded": pack_ok,
        "column_dictionary": load_column_dictionary(),
        "views": [
            view
            for view in catalog.get("views") or []
            if view_visible(claims, list(view.get("permissions") or []))
        ],
    }


CUSTOM_GLOSSARY_MAX_CHARS = 10000
_SESSION_BOOT_TTL_SECONDS = 15.0
_SESSION_BOOT_CACHE_LIMIT = 64
_PACK_PROJECTION_CACHE_LIMIT = 32
_SESSION_BOOT_PACK_CACHE: dict[tuple[str, str], tuple[float, dict[str, Any] | None]] = {}
_PACK_PROJECTION_CACHE: dict[tuple[str, str], tuple[tuple[dict[str, Any], ...], str]] = {}


def _is_valid_ext_route_path(path: Any) -> bool:
    if not isinstance(path, str):
        return False
    cleaned = path.strip()
    return cleaned.startswith("/ext/") and len(cleaned) > 5 and ".." not in cleaned and not any(
        ch.isspace() or ch in "?#\\" for ch in cleaned
    )


def _normalize_custom_view(raw: Any, index: int) -> dict[str, Any] | None:
    if not isinstance(raw, Mapping):
        return None
    view_id = raw.get("view_id").strip() if isinstance(raw.get("view_id"), str) else ""
    route_path = raw.get("route_path").strip() if isinstance(raw.get("route_path"), str) else ""
    if not view_id or not _is_valid_ext_route_path(route_path):
        return None
    raw_perms = raw.get("permissions", [])
    if not isinstance(raw_perms, list) or any(not isinstance(p, str) or p.strip() not in KNOWN_PERMISSIONS for p in raw_perms):
        return None
    raw_sources = raw.get("sources", [])
    if not isinstance(raw_sources, list) or any(not isinstance(s, Mapping) for s in raw_sources):
        return None
    raw_nav = raw.get("nav")
    if "nav" in raw and raw_nav is not None and not isinstance(raw_nav, Mapping):
        return None
    title = (raw.get("title").strip() if isinstance(raw.get("title"), str) else "") or view_id
    nav: dict[str, Any] | None = None
    if isinstance(raw_nav, Mapping):
        label = str(raw_nav.get("label") or title).strip() or title
        prefixes = [p.strip() for p in (raw_nav.get("active_prefixes") or ()) if _is_valid_ext_route_path(p)] if isinstance(raw_nav.get("active_prefixes"), list) else []
        raw_landing = raw_nav.get("landing", {"rank": 0})
        nav = {
            "group": raw_nav["group"] if raw_nav.get("group") in {"日常", "业务", "系统"} else "业务",
            "module_order": raw_nav["module_order"] if isinstance(raw_nav.get("module_order"), int) and not isinstance(raw_nav.get("module_order"), bool) else 1000 + index,
            "module_label": str(raw_nav.get("module_label") or label).strip() or label,
            "icon": str(raw_nav.get("icon") or "Waypoints").strip() or "Waypoints",
            "active_prefixes": prefixes or [route_path],
            "section_catalog": raw_nav["section_catalog"].strip() if isinstance(raw_nav.get("section_catalog"), str) and raw_nav["section_catalog"].strip() else None,
            "label": label,
            "order": raw_nav["order"] if isinstance(raw_nav.get("order"), int) and not isinstance(raw_nav.get("order"), bool) else 100 + index,
            "match": "prefix" if raw_nav.get("match") == "prefix" else "exact",
            "badge_key": None,
            "landing": None if raw_landing is None else {
                "rank": raw_landing["rank"] if isinstance(raw_landing, Mapping) and isinstance(raw_landing.get("rank"), int) and not isinstance(raw_landing.get("rank"), bool) else 0,
                "badge_key": None,
            },
        }
    raw_hints = raw.get("hints") if isinstance(raw.get("hints"), Mapping) else {}
    raw_surface = raw.get("surface") if isinstance(raw.get("surface"), Mapping) else {}
    sources = deepcopy(raw_sources)
    entry: dict[str, Any] = {
        "view_id": view_id,
        "title": title,
        "aliases": [a.strip() for a in raw.get("aliases", ()) if isinstance(a, str) and a.strip()] if isinstance(raw.get("aliases"), list) else [],
        "description": raw["description"].strip() if isinstance(raw.get("description"), str) else "",
        "entity": None,
        "module": "customer_pack",
        "kind": "subview" if raw.get("kind") == "subview" else "page",
        "route": {"name": f"ext:{view_id}"},
        "route_path": route_path,
        "params": [dict(p) for p in raw.get("params", ()) if isinstance(p, Mapping) and isinstance(p.get("name"), str) and p["name"].strip()] if isinstance(raw.get("params"), list) else [],
        "discover": {"searchable": True, "voice": True, "default_for": []},
        "nav": nav,
        "surface": {"web": True, "desktop": bool(raw_surface.get("desktop", True))},
        "permissions": list(dict.fromkeys(p.strip() for p in raw_perms)),
        "hints": {
            k: [x.strip() for x in raw_hints.get(k, ()) if isinstance(x, str) and x.strip()] if isinstance(raw_hints.get(k), list) else []
            for k in ("example_questions", "metrics", "dimensions")
        },
        "sources": sources,
    }
    if not sources:
        entry["no_sources_reason"] = raw["no_sources_reason"].strip() if isinstance(raw.get("no_sources_reason"), str) and raw["no_sources_reason"].strip() else "企业定制专页"
    return entry


# 业务块按需显示（第四期 4.2 b，公开仓 bizhub-bos PR #183 约定的企业配置键 ``enabledBlocks``）：
# 块名就是视图所属模块号（``sales_settlement``、``attendance``……），人事页另标块名 ``hr``。
# 为什么：小企业只用到几块，其余页面摆在导航里是干扰；网页导航、总管和外部助手都从这里取目录，筛一处三头一致
# （页面取数合同，所有者 12-12）。不写或写空等于全开，现有站点零变化。
# 外壳和平台页（首页、设置、开箱、消息、助手）不归业务块，总是留着，免得一份名单把站点关成打不开。
# ``hr`` 只在名单里明确列出才显示：公开安装器也只在明确列出时才装官方人事应用，没装时这几页打开就是空的。
OPT_IN_BLOCKS = frozenset({"hr"})
_ALWAYS_ON_MODULE_PREFIXES = ("kernel.", "platform.")
_BLOCK_NAME_RE = re.compile(r"[a-z0-9_.]{1,64}")


def view_block(view: Mapping[str, Any]) -> str:
    return str(view.get("block") or view.get("module") or "")


def enabled_blocks(profile_pack: Mapping[str, Any] | None) -> frozenset[str] | None:
    """企业配置里要显示的业务块；None 表示没写（全开，选开块除外）。名单不合规矩时按没写处理，不把站点筛空。"""
    raw = profile_pack.get("enabledBlocks") if isinstance(profile_pack, Mapping) else None
    if not isinstance(raw, list) or not raw or not all(isinstance(x, str) and _BLOCK_NAME_RE.fullmatch(x) for x in raw):
        return None
    return frozenset(raw)


def block_visible(view: Mapping[str, Any], blocks: frozenset[str] | None) -> bool:
    block = view_block(view)
    if block in OPT_IN_BLOCKS:
        return blocks is not None and block in blocks
    if blocks is None or block == "customer_pack" or block.startswith(_ALWAYS_ON_MODULE_PREFIXES):
        return True
    return block in blocks


def _parse_profile_pack_projection(
    profile_pack: Mapping[str, Any] | None, *, site: str = "",
) -> tuple[str, tuple[dict[str, Any], ...], str]:
    if not isinstance(profile_pack, Mapping) or not profile_pack:
        return "", (), ""
    subset = {k: profile_pack.get(k) for k in ("customViews", "customGlossary") if k in profile_pack}
    if not subset:
        return "", (), ""
    pack_hash = hashlib.sha256(
        json.dumps(subset, sort_keys=True, ensure_ascii=False, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()[:16]
    cache_key = (str(site or "").strip(), pack_hash)
    if (cached := _PACK_PROJECTION_CACHE.pop(cache_key, None)) is not None:
        _PACK_PROJECTION_CACHE[cache_key] = cached
        return pack_hash, cached[0], cached[1]
    parsed_views: list[dict[str, Any]] = []
    seen_ids, seen_paths = set(), set()
    if isinstance(subset.get("customViews"), list):
        for idx, item in enumerate(subset["customViews"]):
            entry = _normalize_custom_view(item, idx)
            if entry is None or entry["view_id"] in seen_ids or entry["route_path"] in seen_paths:
                continue
            seen_ids.add(entry["view_id"])
            seen_paths.add(entry["route_path"])
            parsed_views.append(entry)
    raw_glossary = subset.get("customGlossary")
    glossary = raw_glossary.strip()[:CUSTOM_GLOSSARY_MAX_CHARS] if isinstance(raw_glossary, str) else ""
    result = (tuple(parsed_views), glossary)
    while len(_PACK_PROJECTION_CACHE) >= _PACK_PROJECTION_CACHE_LIMIT:
        _PACK_PROJECTION_CACHE.pop(next(iter(_PACK_PROJECTION_CACHE)))
    _PACK_PROJECTION_CACHE[cache_key] = result
    return pack_hash, result[0], result[1]


def extract_custom_glossary(profile_pack: Mapping[str, Any] | None, *, site: str = "") -> str:
    return _parse_profile_pack_projection(profile_pack, site=site)[2]


def project_view_catalog(
    base_catalog: Mapping[str, Any], profile_pack: Mapping[str, Any] | None, *, site: str = "",
) -> dict[str, Any]:
    """合并校验合格的 customViews、按 enabledBlocks 筛掉没开的业务块，返回全新视图目录副本，绝不原地修改 _JSON_FILE_CACHE。"""
    all_views = [v for v in (base_catalog.get("views") or ()) if isinstance(v, Mapping)]
    blocks = enabled_blocks(profile_pack)
    base_views = [dict(v) for v in all_views if block_visible(v, blocks)]
    # 目录版本跟着筛法走：前端按版本缓存目录，筛法变了版本不变就会一直用旧导航。
    version = str(base_catalog.get("catalog_version", ""))
    if len(base_views) != len(all_views):
        version = hashlib.sha256(f"{version}:blocks:{','.join(sorted(blocks or ()))}".encode("utf-8")).hexdigest()[:16]
    pack_hash, custom_views, _ = _parse_profile_pack_projection(profile_pack, site=site)
    reserved_ids = {str(v.get("view_id") or "") for v in all_views}
    reserved_paths = {str(v.get("route_path") or "") for v in all_views}
    appended = [deepcopy(v) for v in custom_views if v["view_id"] not in reserved_ids and v["route_path"] not in reserved_paths]
    if appended:
        version = hashlib.sha256(f"{version}:{pack_hash}".encode("utf-8")).hexdigest()[:16]
    return {**base_catalog, "catalog_version": version, "views": [*base_views, *appended]}


def active_erpnext_headers(claims: Mapping[str, object] | None = None) -> dict[str, str] | None:
    """取当前登录人自己的 ERPNext 请求凭证（只读用，绝不回退管理员或后台服务钥匙）。"""
    if person := current_person_erpnext_headers():
        return {k: v for k, v in person.items() if k.lower() != ERPNEXT_CSRF_HEADER.lower()}
    if isinstance(claims, Mapping) and claims.get("credential_kind") == "wecom":
        user = str(claims.get("erpnext_user") or "").strip()
        token = settings.wecom_supervisor_private_tokens.get(user) if user else None
        if token and user in settings.wecom_supervisor_private_bindings.values():
            return {"Authorization": f"token {token}"}
    return None


async def _read_session_profile_pack_with_status(
    claims: Mapping[str, object] | None = None,
) -> tuple[dict[str, Any] | None, bool]:
    try:
        is_generic = settings.generic_runtime or str(get_runtime_registry().payload.get("profile_id") or "") == "generic"
    except Exception:  # noqa: BLE001
        is_generic = False
    if not is_generic:
        return None, True
    base_url = str(settings.erpnext_base_url or "").strip().rstrip("/")
    site = str(settings.erpnext_site or "").strip()
    headers = active_erpnext_headers(claims)
    if not base_url or not headers:
        return None, False
    cred_digest = hashlib.sha256(json.dumps(sorted(headers.items()), separators=(",", ":")).encode("utf-8")).hexdigest()[:24]
    cache_key = (site, cred_digest)
    now = time.monotonic()
    if (cached := _SESSION_BOOT_PACK_CACHE.get(cache_key)) is not None and cached[0] > now:
        return cached[1], True
    try:
        from .erpnext_client import ErpClient

        erp = ErpClient._for_person(base_url, site, headers)
        try:
            boot = await asyncio.wait_for(erp.read_method_get("bizhub_erp.api.desktop_boot"), timeout=5.0)
        finally:
            await erp.close()
    except Exception as exc:  # noqa: BLE001
        logger.warning("session profile pack read skipped: %s", type(exc).__name__)
        return None, False
    if not isinstance(boot, Mapping):
        return None, False
    pack = dict(boot["bizhub_profile_pack"]) if isinstance(boot.get("bizhub_profile_pack"), Mapping) else None
    for k in [k for k, (exp, _) in _SESSION_BOOT_PACK_CACHE.items() if exp <= now]:
        _SESSION_BOOT_PACK_CACHE.pop(k, None)
    while len(_SESSION_BOOT_PACK_CACHE) >= _SESSION_BOOT_CACHE_LIMIT:
        _SESSION_BOOT_PACK_CACHE.pop(next(iter(_SESSION_BOOT_PACK_CACHE)))
    _SESSION_BOOT_PACK_CACHE[cache_key] = (now + _SESSION_BOOT_TTL_SECONDS, pack)
    return pack, True


async def read_session_profile_pack(claims: Mapping[str, object] | None = None) -> dict[str, Any] | None:
    return (await _read_session_profile_pack_with_status(claims))[0]


async def load_session_catalog_projection(
    claims: Mapping[str, object] | None = None,
) -> tuple[dict[str, Any], str]:
    base_catalog = load_view_catalog()
    pack = await read_session_profile_pack(claims)
    site = str(settings.erpnext_site or "").strip()
    return project_view_catalog(base_catalog, pack, site=site), extract_custom_glossary(pack, site=site)


@router.get("/nav-badges")
async def get_nav_badges(
    claims: dict[str, object] = Depends(require_auth),
    db: AsyncSession = Depends(get_business_history_session),
) -> dict[str, Any]:
    """Every navigation badge from one rule, filtered to what this login may read.

    Count authorized current unified identities, excluding retained watches and
    normal execution; failed sources stay unknown.
    """

    from backend.modules.platform.agent_attention.public import build_attention_nav_counts

    return await build_attention_nav_counts(
        db, can_read=lambda permission: view_visible(claims, [permission])
    )
