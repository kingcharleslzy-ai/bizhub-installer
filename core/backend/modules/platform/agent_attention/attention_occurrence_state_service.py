"""Membership and badge projection from the shared work queue."""

from __future__ import annotations

from typing import Any, Callable, Mapping, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from .attention_policy import attention_policy
from .attention_rule_catalog import SEVERITY_RANK, module_hosts, rule_labels_by_type


def attention_membership_modules(item: Mapping[str, Any]) -> set[str]:
    """The one module-membership rule every badge and module list shares.

    An item belongs to its owner module and every module it presents in; mail
    Reviews display in the message module.  A registered module shown inside
    a host module (``AttentionModule.presented_in``) belongs to the host as
    well, so the host badge, the host anomaly list and the module's own tab
    all read the same rows.
    """

    owner = item.get("owner_module_id") or item.get("owner_module")
    modules = set(item.get("presentation_modules") or []) | ({owner} if owner else set())
    if owner == "mail":
        modules.add("wechat")
    hosts = module_hosts()
    for module in list(modules):
        modules.update(hosts.get(module, ()))
    return modules


async def collect_attention_module_membership(
    db: AsyncSession,
    *,
    can_read: Callable[[str], bool],
) -> tuple[frozenset[str], dict[str, Any], dict[str, dict[str, dict[str, Any]]], dict[str, set[str]]] | None:
    """Group the one unified queue per badge module under the shared rule.

    Module pages use all anomalies. Badge counts follow the navigation policy.
    """

    from .work_queue_projection import read_work_queue

    nav = attention_policy().nav_badges
    if nav is None:
        return None
    allowed = {module for module, permission in nav.module_permissions.items() if can_read(permission)}
    # Mail Reviews share the existing message-review grant; display remains in
    # the message module, while sales and procurement keep distinct identities.
    read_modules = allowed | ({"mail"} if "wechat" in allowed else set())
    queue = await read_work_queue(db, allowed_modules=frozenset(read_modules), include_operational=False)
    keys_by_module: dict[str, dict[str, dict[str, Any]]] = {}
    watch_keys_by_module: dict[str, set[str]] = {}
    for item in queue["items"]:
        if item["kind"] not in {"anomaly", "attention"}:
            continue
        modules = attention_membership_modules(item)
        if item["kind"] == "attention":
            # Retained watches never light the anomaly count; they feed the
            # read-only watch_count so modules can show a "关注 N" chip.
            for module in modules & allowed:
                watch_keys_by_module.setdefault(module, set()).add(item["item_key"])
            continue
        for module in modules & allowed:
            keys_by_module.setdefault(module, {})[item["item_key"]] = item
    return frozenset(allowed), queue, keys_by_module, watch_keys_by_module


def _badge_entry(
    members: Sequence[str],
    *,
    keys_by_module: Mapping[str, Mapping[str, Any]],
    watch_keys_by_module: Mapping[str, Mapping[str, Any]],
    queue: Mapping[str, Any],
    push_only: bool = False,
) -> dict[str, Any]:
    keys: dict[str, Any] = {}
    for member in members:
        keys.update(keys_by_module.get(member, {}))
    if push_only:
        keys = {key: item for key, item in keys.items() if item["notification_class"] == "urgent_attention"}
    total = len(keys) if queue["total"] is not None else None
    highest = max((item["severity"] for item in keys.values()),
        key=lambda value: SEVERITY_RANK.get(value, 2), default="ok")
    # 待办数（等你回复的待审）这里数不出来：角标这份清单读队列时就不带待审（include_operational=False，11-22 起只收
    # 异常和关注）。原先照旧数 kind == "review"，恒得 0 却当真数报出去，总管和模块页会说成“没有要你处理的”。
    # 要你处理几件只认“异常和关注”工作台的 Attention Board（页面取数合同，所有者 12-12，#4271，导航、手机待办、
    # 总管读同一份），这里不另算一套；照计数合同“总数未知给 null、不折成 0”报未知。角标 count 不变。
    watch_total = len(set().union(*(watch_keys_by_module.get(member, set()) for member in members))) if members else 0
    return {"count": total, "attention_count": total,
        "todo_count": None, "severity": highest,
        "watch_count": watch_total if total is not None else None,
        "known_count": len(keys), "status": "ok" if total is not None else "unknown"}


async def build_attention_nav_counts(
    db: AsyncSession,
    *,
    can_read: Callable[[str], bool],
) -> dict[str, Any]:
    """Union of authorized current unified identities; retained watches stay unlit but count separately."""
    nav = attention_policy().nav_badges
    if nav is None:
        return {"contract": "attention.nav-counts.v1", "modules": {}, "groups": {}}
    collected = await collect_attention_module_membership(db, can_read=can_read)
    if collected is None:
        return {"contract": "attention.nav-counts.v1", "modules": {}, "groups": {}}
    allowed, queue, keys_by_module, watch_keys_by_module = collected

    def entry(members: Sequence[str], *, push_only: bool = True) -> dict[str, Any]:
        return _badge_entry(members, keys_by_module=keys_by_module,
            watch_keys_by_module=watch_keys_by_module, queue=queue, push_only=push_only)

    return {"contract": "attention.nav-counts.v1",
        "modules": {name: entry([name], push_only=name not in nav.count_all_anomalies) for name in sorted(allowed)},
        "groups": {name: entry(members) for name, members in nav.groups.items() if set(members) <= allowed},
        "data_as_of": queue["data_as_of"], "completeness": queue["completeness"],
        # 规则清单的中文名，页面把裸异常代码翻成中文用（与工作队列同一份清单）。
        "rule_labels": rule_labels_by_type()}
