"""Build-time-only source discovery for rule governance.

``backend.kernel.rule_governance`` is imported by serving processes (Resident
AI attention, MCP projections, submit-gate readers), and on 2026-09-19 a
repository source walk reached inside a production worker round. Everything in
this module walks the repository and imports ``scripts/``: it is imported only
by the build-time generators and guards
(``scripts/architecture/generate_rule_governance_indexes.py``,
``scripts/architecture/check_rule_change_placement.py``) through
``build_surface_ownership_index``, which defers its import to call time. No
web or worker code path may import it.
"""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any, Mapping

from backend.kernel.rule_governance import sha256_bytes


def _surface_key(*, kind: str, ref: str, source: str) -> str:
    payload = json.dumps(
        {"kind": kind, "ref": ref, "source": source},
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return sha256_bytes(payload)


def discover_source_build_surfaces(
    root: Path,
    profiles: Mapping[str, Mapping[str, Any]],
) -> list[dict[str, Any]]:
    from scripts.architecture.audit_cp1a_system_map import build_system_map

    actual = build_system_map(root).get("actual_surfaces") or {}
    rows: list[dict[str, Any]] = []

    def add(kind: str, ref: str, source: str, **extra: Any) -> None:
        row = {
            "surface_key": _surface_key(kind=kind, ref=ref, source=source),
            "kind": kind,
            "ref": ref,
            "source": source,
            "discovery": "repository_source_scan",
        }
        row.update(extra)
        rows.append(row)

    for item in actual.get("backend_routes") or []:
        add(
            "route",
            f"{item['surface_id']}|{item['method']}|{item['path']}",
            str(item["source"]),
        )
    for item in actual.get("background_tasks") or []:
        add(
            "job",
            f"{item['kind']}|{item['source']}|{item['target']}",
            str(item["source"]),
        )
    for item in actual.get("mcp_tools") or []:
        add("mcp_tool", str(item["name"]), str(item["source"]))
    add(
        "mcp_tool",
        "architecture_plan_rule_change",
        "backend/modules/platform/agent_interface/bizhub_mcp_service.py",
        discovery="build_time_governance_tool",
    )
    for item in actual.get("frontend_routes") or []:
        add(
            "ui_route",
            f"{item['surface_id']}|{item['path']}",
            str(item["source"]),
        )
    for item in actual.get("frontend_navigation") or []:
        add(
            "ui_route",
            f"{item['surface_id']}|{item['navigation_key']}|{item['to']}",
            str(item["source"]),
            route_ref=f"{item['surface_id']}|{item['to']}",
        )
    for item in actual.get("model_tables") or []:
        add(
            "model",
            str(item["model_class"]),
            str(item["source"]),
            table=str(item["table"]),
        )
        add(
            "table",
            str(item["table"]),
            str(item["source"]),
            model=str(item["model_class"]),
        )
    for item in actual.get("record_type_owners") or []:
        add(
            "record_type",
            str(item["record_type"]),
            "backend/kernel/runtime/business_write_ownership_service.py",
            canonical_writer=str(item["canonical_writer"]),
        )
    for profile_id, registry in profiles.items():
        effective = registry.get("effective_system_map") or {}
        for ref in effective.get("backend_routes") or []:
            add(
                "route",
                str(ref),
                f"profile-build://{profile_id}",
                discovery="profile_build_route_registry",
            )
        for ref in effective.get("frontend_routes") or []:
            add(
                "ui_route",
                str(ref),
                f"profile-build://{profile_id}",
                discovery="profile_build_frontend_route_registry",
            )
        for table in effective.get("model_tables") or []:
            add(
                "table",
                str(table),
                f"profile-build://{profile_id}",
                discovery="profile_build_model_catalog",
            )
        for item in effective.get("runtime_actions", {}).get(
            "items", []
        ):
            action_id = (
                str(item.get("action_id") or "")
                if isinstance(item, Mapping)
                else str(item).split("|", 1)[0]
            )
            add(
                "action",
                action_id,
                f"profile-build://{profile_id}",
                discovery="profile_build_action_registry",
            )
        for item in (registry.get("assembly") or {}).get("startup_hooks") or []:
            ref = (
                f"{profile_id}|{item['hook_id']}|{item['factory']}|"
                f"profile_scope={item['profile_scope']}"
            )
            add(
                "startup_hook",
                ref,
                "backend/main.py",
                discovery="profile_build_startup_hook",
            )
        for item in (registry.get("assembly") or {}).get("jobs") or []:
            add(
                "job",
                str(item["job_id"]),
                f"profile-build://{profile_id}",
                discovery="profile_build_job_registry",
            )
    unique: dict[tuple[str, str], dict[str, Any]] = {}
    for item in rows:
        if not item["ref"]:
            continue
        identity = (str(item["kind"]), str(item["ref"]))
        previous = unique.get(identity)
        if previous is None or (
            str(previous["discovery"]).startswith("profile_build_")
            and item["discovery"] == "repository_source_scan"
        ):
            unique[identity] = item
    return sorted(unique.values(), key=lambda item: (item["kind"], item["ref"], item["source"]))


def _guard_names(node: Any, policies: Mapping[str, Any]) -> list[Any]:
    """Guards inside ``Depends(...)`` under ``node``: a callable name, or the literal
    ``ManagementRoutePolicy`` a ``require_management_route_access(...)`` guard is built from
    (inline or through a module variable in ``policies``)."""

    import ast

    guards: list[Any] = []
    for call in ast.walk(node):
        if isinstance(call, ast.Call) and getattr(call.func, "id", getattr(call.func, "attr", "")) == "Depends":
            for arg in call.args:
                if policy := _literal_policy(arg):
                    guards.append(policy)
                    continue
                target = arg.func if isinstance(arg, ast.Call) else arg
                name = str(getattr(target, "id", getattr(target, "attr", "")) or "")
                if name in policies:
                    guards.append(policies[name])
                elif name:
                    guards.append(name)
    return guards


def _literal_policy(node: Any) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]] | None:
    """(read, write, read-only operations) of ``require_management_route_access(ManagementRoutePolicy(...))``."""

    import ast

    if not (isinstance(node, ast.Call) and getattr(node.func, "id", "") == "require_management_route_access" and node.args):
        return None
    policy = node.args[0]
    if not (isinstance(policy, ast.Call) and getattr(policy.func, "id", "") == "ManagementRoutePolicy"):
        return None
    values = [ast.literal_eval(arg) for arg in policy.args]
    return tuple(values[0]), tuple(values[1]), tuple(values[2] if len(values) > 2 else ())


def _endpoint_guards(root: Path, source: str, line: int, router: str, cache: dict[str, Any]) -> tuple[str, list[Any]]:
    """(endpoint name, guards of the endpoint and of its router) for one discovered route."""

    import ast

    if source not in cache:
        tree = ast.parse((root / source).read_text(encoding="utf-8"))
        policies = {
            str(target.id): policy
            for node in tree.body if isinstance(node, ast.Assign) and (policy := _literal_policy(node.value))
            for target in node.targets if isinstance(target, ast.Name)
        }
        cache[source] = (tree, policies)
    tree, policies = cache[source]
    endpoint, guards = "", []
    for node in ast.walk(tree):
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)) and (
            node.lineno == line or any(item.lineno == line for item in node.decorator_list)
        ):
            endpoint = node.name
            guards = _guard_names(ast.Module(body=[*node.decorator_list, node.args], type_ignores=[]), policies)
            break
    for node in tree.body:
        if isinstance(node, ast.Assign) and any(getattr(target, "id", "") == router for target in node.targets):
            guards += _guard_names(node.value, policies)
    return endpoint, guards


def build_route_catalog(
    *,
    root: Path,
    routes: list[Mapping[str, Any]],
    bindings: list[Mapping[str, Any]],
    manifests: list[Mapping[str, Any]],
    policy_for: Any,
    endpoint_guards: Mapping[str, str],
) -> list[dict[str, Any]]:
    """One catalog row per registered route: owner module, auth, permissions, effect, stability.

    ``routes`` are the discovered mounted routes (``mount_sources`` line N is
    ``bindings[N-1]``). A ``management:<key>`` binding is guarded by
    ``policy_for(key)`` (read permissions for GET/HEAD and the policy's
    read-only operations, write permissions otherwise); a router bound with
    ``none`` by its own literal management
    policy, else the first endpoint or router guard named in ``endpoint_guards``,
    else it is public (the endpoint checks its own signature or cookie). Other surfaces are
    their own gateway apps. ``stability`` / ``replaced_by`` are what each
    module declares on its route (default ``internal``).
    """

    declared = {
        f"{route['surface_id']}|{route['method']}|{route['path']}": (str(manifest["module_id"]), route)
        for manifest in manifests
        for route in (manifest.get("surfaces") or {}).get("routes") or []
    }
    discovered = {f"{item['surface_id']}|{item['method']}|{item['path']}": item for item in routes}
    cache: dict[str, Any] = {}
    catalog: list[dict[str, Any]] = []
    for key in sorted(declared):
        module_id, route = declared[key]
        item = discovered.get(key) or {}
        dependencies = {
            str(bindings[int(source["line"]) - 1]["dependency"])
            for source in item.get("mount_sources") or []
            if source.get("source") == "runtime-profile-assembly"
        }
        dependency = sorted(dependencies)[0] if dependencies else "none"
        endpoint, guards = (
            _endpoint_guards(root, str(item["source"]), int(item["line"]), str(item.get("router") or ""), cache)
            if item.get("source", "").endswith(".py") else ("", [])
        )
        read_method = route["method"] in {"GET", "HEAD"}
        permissions: list[str] = []
        if route["surface_id"] != "management_api":
            auth, effect = "gateway", "read" if read_method else "write"
        elif dependency.startswith("management:"):
            policy = policy_for(dependency.split(":", 1)[1])
            is_read = read_method or endpoint in policy.read_only_operations
            auth, effect = "management", "read" if is_read else "write"
            permissions = list(policy.read_permissions if is_read else policy.write_permissions)
        elif policy := next((guard for guard in guards if isinstance(guard, tuple)), None):
            is_read = read_method or endpoint in policy[2]
            auth, effect = "management", "read" if is_read else "write"
            permissions = list(policy[0] if is_read else policy[1])
        else:
            auth = next(
                (endpoint_guards[name] for name in guards if isinstance(name, str) and name in endpoint_guards), "public"
            )
            effect = "read" if read_method else "write"
        if route.get("effect") in {"read", "write"}:
            # 方法和权限策略推不出读写的（没有权限策略的 POST 只读，如卡片详情），以模块登记里声明的为准
            effect = str(route["effect"])
        row = {
            "surface_id": route["surface_id"], "method": route["method"], "path": route["path"],
            "module_id": module_id, "auth": auth, "permissions": permissions, "effect": effect,
            "stability": str(route.get("stability") or "internal"),
        }
        if route.get("replaced_by"):
            row["replaced_by"] = str(route["replaced_by"])
        catalog.append(row)
    return catalog


def render_route_catalog_markdown(catalog: list[Mapping[str, Any]], *, profile_id: str, generator: str) -> str:
    """The outside-facing API description: every stable route, then internal counts per module."""

    stable = [row for row in catalog if row["stability"] == "stable"]
    lines = [
        f"# {profile_id} 对外接口（生成文件，勿手改）",
        "",
        f"由 `{generator}` 从运行注册表的路由目录（`assembly.route_catalog`，`RuntimeRegistry.route_catalog()`）生成。",
        "每条路由由所属模块在清单 `surfaces.routes[]` 登记；鉴权方式、权限、读写按实际挂载算出；"
        "`stability: stable` 是对外承诺，改名或退役只能经 `replaced_by` 指向新路径。",
        "",
        f"对外稳定 {len(stable)} 条，内部 {len(catalog) - len(stable)} 条，共 {len(catalog)} 条。",
        "",
        "| 方法 | 路径 | 模块 | 鉴权 | 权限 | 读写 | 改名/退役去向 |",
        "| --- | --- | --- | --- | --- | --- | --- |",
    ]
    for row in stable:
        lines.append(
            f"| {row['method']} | `{row['path']}` | {row['module_id']} | {row['auth']} | "
            f"{'、'.join(row['permissions']) or '—'} | {row['effect']} | {row.get('replaced_by') or '—'} |"
        )
    internal: dict[str, int] = {}
    for row in catalog:
        if row["stability"] != "stable":
            internal[row["module_id"]] = internal.get(row["module_id"], 0) + 1
    lines += ["", "## 内部接口（不对外承诺）", "", "| 模块 | 条数 |", "| --- | --- |"]
    lines += [f"| {module_id} | {count} |" for module_id, count in sorted(internal.items())]
    return "\n".join(lines) + "\n"
