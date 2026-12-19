"""Current business attention, projected from numbered ERPNext ToDos."""

from collections import defaultdict
from html import unescape
import re

from backend.kernel.runtime.public import once_per_read

from .attention_policy import attention_rules, attention_runtime_registry, native_todo_projections

_FIELDS = [
    "name", "bizhub_todo_key", "status", "description", "priority", "reference_type",
    "reference_name", "allocated_to", "creation", "modified", "bizhub_attention_since",
    "bizhub_watch_reason", "_user_tags",
]
_BREAK = re.compile(r"<br\s*/?>|</(?:p|div|li)>", re.I)
_TAG = re.compile(r"<[^>]*>")
# 分类标签 → 待办类别，顺序和页面 ``kindOf`` 一样（异常、关注、待审，取第一个命中的）。
_KIND_LABELS = {"异常": "anomaly", "关注": "attention", "待审": "review"}


def _tag_kind(copies):
    """待办自带标签里的分类：第一份带分类标签的副本说了算（和页面同一认法）；都没打返回空。"""
    for copy in copies:
        tags = [tag.strip() for tag in str(copy.get("_user_tags") or "").split(",")]
        found = next((label for label in _KIND_LABELS if label in tags), None)
        if found:
            return found
    return ""


class NativeAttentionUnavailable(RuntimeError):
    pass


def _ledger(symbol):
    return attention_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _text(value):
    return "\n".join(
        line for part in _BREAK.split(str(value or ""))
        if (line := unescape(_TAG.sub("", part)).strip())
    )


def _catalog():
    rules = {}
    for rule_id, rule in attention_rules().items():
        _, module, code, _ = rule_id.split(".")
        for scope in (module, *rule.native_scopes):
            rules[(scope, code)] = (module, rule_id, rule)
    registry = attention_runtime_registry()
    for code, event in registry.duty_desk_event_kinds().items():
        native = event.get("native_todo")
        if native:
            module = native.get("module", event["module_id"])
            rules[(native["scope"], code)] = (
                module, f"bizhub.{module}.{code}.v1", None
            )
    return rules


def _unregistered_listed():
    """登记外的编号待办也列出来（通用档案）。

    为什么：通用站的业务流程（报销待审批、回单金额对不上、模糊采购待核对等）建的编号待办大多没有逐条登记成规则，
    原来只认登记过的前缀，这些待办在“要你办”和待办处理入口里都看不到、也办不了（所有者 12-12 首日真机）；
    和工作台报表 Attention Board、页面同一口径：登记外的前缀归“其他”，不藏起来，算哪一类看待办自带标签，没打过算异常。
    企业站的前缀都逐条登记过，照旧只认登记的，不改它。"""
    from backend.config import settings

    return settings.generic_runtime


_UNREGISTERED_MODULE = "platform"
# 这几类编号待办另有专门的读法和处理入口：值班台自己的领活待办（duty:）、微信和邮件待审（工作队列的待审一栏）。
_OWN_ENTRY_SCOPES = frozenset({"duty", "wechat-review", "mail-review"})


async def _load(status, *, key=None):
    catalog = _catalog()
    listed = _unregistered_listed()
    if not catalog and not listed:
        return []
    filters = [["status", "=", status] if isinstance(status, str) else ["status", "in", list(status)]]
    scopes = None if key or listed else [
        ["bizhub_todo_key", "like", f"{scope}:%"] for scope in sorted({key[0] for key in catalog})]
    if key:
        filters.append(["bizhub_todo_key", "=", key])
    elif listed:
        filters.append(["bizhub_todo_key", "is", "set"])
    projections = native_todo_projections(attention_runtime_registry())
    short_keys = {event["native_todo"]["scope"]: code
                  for code, event in attention_runtime_registry().duty_desk_event_kinds().items()
                  if event.get("native_todo") and event["native_todo"]["scope"] in projections}
    fields = list(dict.fromkeys([*_FIELDS, *(field for projection in projections.values() for field in projection.fields)]))
    rows = await _ledger("read_numbered_todos")(
        fields=fields, filters=filters, or_filters=scopes, order_by="creation desc, name asc",
        live=status == "Open",
    )
    if rows is None:
        raise NativeAttentionUnavailable("ERPNext 待办读取失败")
    groups = defaultdict(list)
    for row in rows:
        key = str(row.get("bizhub_todo_key") or "")
        scope, _, suffix = key.partition(":")
        code, _, subject = suffix.partition(":")
        if not subject:
            # Previously projected growth watches use only a hash after the scope.
            code, subject = short_keys.get(scope, "resident_attention"), code
        if subject and ((scope, code) in catalog or (listed and scope not in _OWN_ENTRY_SCOPES)):
            event = None if status == "Open" else row.get("bizhub_attention_since")
            rule = catalog.get((scope, code)) or (_UNREGISTERED_MODULE, f"bizhub.{_UNREGISTERED_MODULE}.{code}.v1", None)
            groups[(key, event)].append((subject, code, row, rule))

    items = []
    for (key, _event), group in groups.items():
        # Allocations are independent ToDos. One event is represented by all
        # of its copies, with a stable timestamp even after an ordinary edit.
        subject, code, row, (module, rule_id, rule) = group[0]
        opened_at = min(str(copy.get("bizhub_attention_since") or copy["creation"]) for _, _, copy, _ in group)
        watch = next((str(copy["bizhub_watch_reason"]) for _, _, copy, _ in group
                      if copy.get("bizhub_watch_reason")), "")
        text = _text(row["description"])
        fields = dict(line.split("：", 1) for line in text.splitlines() if "：" in line)
        if code == "resident_attention" and (declared := catalog.get((module, fields.get("异常类型")))):
            module, rule_id, rule = declared
            code = fields["异常类型"]
        # 分类先看待办自带的标签（所有者在工作台改过“关注 ⇄ 异常”的，标签就是改过的那一类，页面、大屏、
        # 工作队列和值班台领取范围都按它认）；还没打标签的按规则默认。
        registered = (key.partition(":")[0], code) in catalog or rule is not None
        if rule is None and not registered:
            # 登记外的编号待办：算哪一类看待办自带标签，没打过算异常（和扩展包 todo_kind 默认一致）。
            kind = _KIND_LABELS.get(_tag_kind(copy for _, _, copy, _ in group)) or "anomaly"
        else:
            kind = "todo" if rule is None else (
                _KIND_LABELS.get(_tag_kind(copy for _, _, copy, _ in group)) or _KIND_LABELS.get(rule.native_kind)
            )
        projection = projections.get(key.partition(":")[0])
        state_reason = ""
        if projection:
            kind, state_reason = projection.classify(row)
        if not kind:
            continue
        if watch:
            kind = "attention"
        business_time = fields.get("业务时间", "")
        push = kind == "anomaly" and rule is not None and rule.notification_class == "urgent_attention" and (
            not rule.native_from or business_time[:10] >= rule.native_from
        )
        items.append({
            "key": key, "module": module, "rule_id": rule_id, "code": code or "resident_attention",
            "kind": kind, "label": fields.get("对象") or row.get("reference_name") or subject,
            "reason": state_reason or fields.get("原因") or text, "watch_reason": watch, "subject": subject,
            "waybill_no": fields.get("运单号"), "workstation": fields.get("炉号"), "business_time": business_time,
            "push": push,
            "opened_at": opened_at, "modified": max(str(copy["modified"]) for _, _, copy, _ in group),
            "owner_resolution": projection is None, "rule_kind": rule.native_kind if rule else None,
            "state_fingerprint": "|".join(str(row.get(field) or "") for field in projection.fields) if projection else "",
            "rows": [copy for _, _, copy, _ in group],
        })
    return sorted(items, key=lambda item: (item["opened_at"], item["key"]), reverse=True)


async def read_native_attention(*, status="Open"):
    # 本来就要实时：角标和通知随原生待办变化。同一次页面读复用结果。
    return await once_per_read("native_attention", status, lambda: _load(status))


async def resolve_native_todo(key, *, outcome, note, opened_at=None, modified=None):
    """Preview and apply the decision to the exact allocations the owner saw."""
    from .read_scope import allowed_read_modules

    allowed = allowed_read_modules()
    target = next(iter(await _load("Open", key=key)), None)
    if target is None or (allowed is not None and target["module"] not in allowed):
        raise ValueError("这条待办已关闭或当前账号无法处理")
    if not target["owner_resolution"]:
        raise ValueError("请从原业务单据办理这条待办")
    if (opened_at is not None and target["opened_at"] != opened_at) or (
        modified is not None and target["modified"] != modified
    ):
        raise ValueError("待办刚变过，请刷新后再处理")
    # 转为关注只能从异常转；转为异常针对所有关注（值班台转来的，和规则天生默认就归关注的）。
    if (outcome == "watch" and target["kind"] != "anomaly") or (
        outcome == "restore" and target["kind"] != "attention"
    ):
        raise ValueError("这条待办当前不能这样处理")
    action = {"op": "resolve_todo", "key": key, "outcome": outcome, "note": note,
              "expected": {row["name"]: row["modified"] for row in target["rows"]}}
    await _ledger("apply_numbered_todo_resolution")(action)
    # 本进程刚改了待办：给人看的队列下次现算（kernel read_summary 的统一口径）。
    from backend.kernel.runtime.public import forget_summaries

    forget_summaries()
    current = next(iter(await _load("Open", key=key)), None)
    if outcome == "close":
        return {"verified": current is None, "closed": current is None}
    # 转为异常时规则本身是“待审”的会恢复成“待审”（扩展包 _resolve_todo 同一认法），其余回“异常”。
    want_tags = {"关注"} if outcome == "watch" else ({"待审", "异常"} if target.get("rule_kind") == "待审" else {"异常"})
    verified = current is not None and current["opened_at"] == target["opened_at"] and (
        {row["name"]: row["allocated_to"] for row in current["rows"]}
        == {row["name"]: row["allocated_to"] for row in target["rows"]}
    ) and all(str(row.get("bizhub_watch_reason") or "") == (note if outcome == "watch" else "")
              and _tag_kind([row]) in want_tags for row in current["rows"])
    return {"verified": verified, "kind": current["kind"] if current else None}
