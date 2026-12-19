"""The one rule catalog read and the one display grouping of attention items.

Each enabled module registers its own rules (Chinese name, display family,
subject noun, default notification class, close hint) on ``AttentionRule``
through its existing ``attention.policy.<module_id>`` contribution.  This file
only reads those declarations: it labels work-queue items and folds them into
display groups that every client (dashboard, board, module pages, phone
workbench, director report) shows as-is.  It never decides whether an anomaly
exists and never changes a count: group counts are per subject.
"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from .attention_policy import attention_modules, attention_rules
from .current_anomaly_projection_service import current_anomaly_identity_count

# 平台自带模块的中文名与异常页（唯一一份）；企业私有模块经 attention policy 的
# ``attention_modules`` 登记，登记的条目优先。
_PLATFORM_MODULES: dict[str, tuple[str, str]] = {
    "growth": ("生长", "/growth/anomalies"),
    "processing": ("加工", "/processing/anomalies"),
    "inventory": ("库存", "/inventory/anomalies"),
    "sales": ("销售", "/sales/anomalies"),
    "procurement": ("采购", "/procurement/anomalies"),
    "wechat": ("消息平台", "/messages"),
    "mail": ("邮件", "/messages"),
    "logistics": ("物流", "/logistics/anomalies"),
    "system": ("系统", ""),
    "external_sync": ("外部同步", ""),
}


def module_label(module: str) -> str:
    entry = attention_modules().get(module)
    if entry is not None:
        return entry.label
    return _PLATFORM_MODULES.get(module, (module, ""))[0]


def module_route(module: str, default: str = "") -> str:
    entry = attention_modules().get(module)
    route = entry.route if entry is not None else _PLATFORM_MODULES.get(module, ("", ""))[1]
    return route or default


def module_hosts() -> dict[str, tuple[str, ...]]:
    """Registered module -> the modules whose views also show it."""

    return {key: entry.presented_in for key, entry in attention_modules().items() if entry.presented_in}


def module_hosted_by(host: str) -> set[str]:
    """Modules shown inside ``host``'s views besides its own."""

    return {key for key, hosts in module_hosts().items() if host in hosts}


# 类别顺序：异常 → 受阻 → 关注 → 进度。
CATEGORY_ORDER = ("business_anomaly", "processing_blocked", "retained_attention", "progress")
CATEGORY_LABELS = {
    "business_anomaly": "业务异常",
    "processing_blocked": "处理受阻",
    "retained_attention": "持续关注",
    "progress": "执行进度",
}
SEVERITY_RANK = {"critical": 3, "warning": 2, "info": 1, "ok": 0}
_GROUP_SUBJECT_SAMPLES = 3


def item_rule_id(item: Mapping[str, Any]) -> str:
    """The formal rule id of a work-queue item, or "" for reviews/cases."""

    if item.get("kind") == "anomaly" and str(item.get("source_ref") or "").startswith("bizhub."):
        return str(item["source_ref"])
    anomaly_type = str(item.get("anomaly_type") or "").strip()
    owner = str(item.get("owner_module_id") or "").strip()
    return f"bizhub.{owner}.{anomaly_type}.v1" if anomaly_type and owner else ""


def rule_catalog_fields(item: Mapping[str, Any]) -> dict[str, str]:
    """Catalog words for one item; unregistered rules fall back to existing fields."""

    rule_id = item_rule_id(item)
    rule = attention_rules().get(rule_id) if rule_id else None
    subject_label = str(item.get("subject_label") or "")
    label = (rule.label_zh if rule else "") or (
        subject_label.split(" · ")[0] if " · " in subject_label else ""
    ) or CATEGORY_LABELS.get(str(item.get("category") or ""), "事项")
    family_key = (rule.family_key if rule else "") or rule_id or f"item:{item.get('item_key') or ''}"
    return {
        "rule_label_zh": label,
        "family_key": family_key,
        "family_label_zh": (rule.family_label_zh if rule else "") or label,
        "subject_noun_zh": (rule.subject_noun_zh if rule else "") or "事项",
    }


def anomaly_type_label_zh(anomaly_type: Any, *, owner_module: str = "", default: str = "异常") -> str:
    """Catalog name of a bare anomaly type, for summaries that only kept the type."""

    text = str(anomaly_type or "").strip()
    rules = attention_rules()
    rule = rules.get(f"bizhub.{owner_module}.{text}.v1") if owner_module else None
    if rule is None:
        rule = next((value for key, value in rules.items() if key.split(".")[2:3] == [text]), None)
    return (rule.label_zh if rule else "") or default


def rule_labels_by_type() -> dict[str, str]:
    """Every registered anomaly type's Chinese name (for clients that see bare codes)."""

    labels: dict[str, str] = {}
    for rule_id, rule in attention_rules().items():
        parts = rule_id.split(".")
        if len(parts) >= 4 and rule.label_zh:
            labels.setdefault(parts[2], rule.label_zh)
    return labels


def rule_close_hint_zh(rule_id: str) -> str:
    rule = attention_rules().get(str(rule_id or ""))
    return rule.close_hint_zh if rule else ""


# 规则没写“怎样算解决”时页面说的话：异常页和规则页同一份。
REVIEW_CLOSE_HINT_ZH = "完成这条人工复核后自动消失。"
DEFAULT_CLOSE_HINT_ZH = "相关正式记录保存后系统会立即复查，确认不再出现即自动关闭。"


def default_close_hint_zh(*, review: bool) -> str:
    return REVIEW_CLOSE_HINT_ZH if review else DEFAULT_CLOSE_HINT_ZH


def annotate_rule_catalog(items: Iterable[dict[str, Any]]) -> None:
    for item in items:
        item.update(rule_catalog_fields(item))


def group_attention_items(items: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
    """Fold items of one category, one owner module and one rule family into a group.

    Order: category (异常 → 受阻 → 关注 → 进度), then larger groups first.
    ``count`` is the per-subject count of the group's items.
    """

    buckets: dict[str, list[Mapping[str, Any]]] = {}
    fields_by_key: dict[str, dict[str, str]] = {}
    for item in items:
        fields = rule_catalog_fields(item)
        category = str(item.get("category") or "business_anomaly")
        key = f"{category}|{item.get('owner_module_id') or 'system'}|{fields['family_key']}"
        buckets.setdefault(key, []).append(item)
        fields_by_key.setdefault(key, fields)
    groups = []
    for key, members in buckets.items():
        first = members[0]
        category, owner, _family = key.split("|", 2)
        fields = fields_by_key[key]
        count = current_anomaly_identity_count(members) or len(members)
        owner_label = module_label(owner)
        subjects: list[str] = []
        for member in members:
            label = str(member.get("subject_label") or "")
            label = label.split(" · ", 1)[1] if " · " in label else label
            if label and label not in subjects:
                subjects.append(label)
        groups.append({
            "group_key": key,
            "category": category,
            "category_label_zh": CATEGORY_LABELS.get(category, category),
            "owner_module_id": owner,
            "owner_module_label_zh": owner_label,
            "family_key": fields["family_key"],
            "family_label_zh": fields["family_label_zh"],
            "subject_noun_zh": fields["subject_noun_zh"],
            "title_zh": f"{owner_label} · {fields['family_label_zh']} {count} 件",
            "count": count,
            "item_keys": [str(member.get("item_key") or "") for member in members],
            "rule_ids": sorted({rule for member in members if (rule := item_rule_id(member))}),
            "subject_labels": subjects[:_GROUP_SUBJECT_SAMPLES],
            "more_subjects": max(0, len(subjects) - _GROUP_SUBJECT_SAMPLES),
            "severity": max((str(member.get("severity") or "info") for member in members),
                            key=lambda value: SEVERITY_RANK.get(value, 0)),
            "route": str(first.get("route") or ""),
        })
    order = {category: index for index, category in enumerate(CATEGORY_ORDER)}
    groups.sort(key=lambda group: (order.get(group["category"], len(order)), -group["count"], group["group_key"]))
    return groups


def registered_rule_texts(*, can_read: Callable[[str], bool]) -> dict[str, list[dict[str, Any]]]:
    """Every registered anomaly rule's text, keyed ``<module>:<family>``, for the read-only rule map.

    Reads the same catalog every client uses (``label_zh`` … ``close_hint_zh``);
    a module the login may not read is left out.  Nothing is counted or
    evaluated here: this is the rule text, not the current anomalies.
    """

    from .attention_policy import attention_policy

    nav = attention_policy().nav_badges
    permissions = dict(nav.module_permissions) if nav is not None else {}
    families: dict[str, list[dict[str, Any]]] = {}
    for rule_id, rule in attention_rules().items():
        parts = rule_id.split(".")
        if len(parts) < 4 or not rule.label_zh:
            continue
        module = parts[1]
        if module in permissions and not can_read(permissions[module]):
            continue
        families.setdefault(f"{module}:{rule.family_key}", []).append({
            "label_zh": rule.label_zh,
            "kind_zh": rule.native_kind or "异常",
            "close_hint_zh": rule.close_hint_zh or default_close_hint_zh(review=rule.native_kind == "待审"),
        })
    return families
