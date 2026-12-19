"""通用字段缺省口径：来源没写某个字段时，按固定顺序取值，并说明取自哪里。

顺序：来源明写 > 同一段的表头继承 > 企业设定的缺省值 > 问人。和时间口径
（``source_time_policy``）同一思路：客户只登记规则，通用层负责套用；按缺省取的值
在证据里留痕（“企业缺省值（来源没写…）”）。

表头继承（``ReportHeaderScope``）：日报类文字里，表头上的属性（如规格）往下套用到
后面每一行，直到下一个表头。别的物料那一行只管它自己；它会不会结束当前表头，
由企业登记（默认不结束）。“另一批”这类分隔词打断继承，之后没写的行转人工，不套
缺省值；一行写了两个表头值也转人工。数量行按企业登记的标记词认（如“上盘310片”）。

别的企业怎么设：在自己的编译策略里登记
- ``FieldDefaultRule("spec", "10*10*5", frozenset({"slice_mount"}), item_category="某品类",
  source_groups=frozenset({"切片车间日报"}))``：没写规格时的缺省值；
- ``ReportHeaderScope(field="spec", item_category="某品类", quantities=(ReportQuantityRule(...),),
  other_item_words=..., break_words=..., stage_words=...)``：日报的表头写法。
不登记就没有缺省值、不做表头继承，缺了照常问人。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from typing import Any, Iterable, Mapping, Sequence

_DIMENSIONS = r"\d+(?:\.\d+)?\s*[*xX×＊]\s*\d+(?:\.\d+)?\s*[*xX×＊]\s*\d+(?:\.\d+)?"
_LINE_SPLIT = re.compile(r"\r\n|[\n\r；;]")
_NUMBER_AFTER = r"\s*[:：=–—-]?\s*(\d+)(?![\d.*xX×＊])"
SCOPE_UNPROVEN = "report_header_scope_unproven"


@dataclass(frozen=True)
class FieldDefaultRule:
    """某类单据、某类物品没写 ``field`` 时取 ``value``；``source_groups`` 为空表示所有来源群。"""

    field: str
    value: str
    record_types: frozenset[str]
    item_category: str = ""
    source_groups: frozenset[str] = field(default_factory=frozenset)

    def governs(self, *, record_type: str, field: str, item_category: str = "", source_group: str = "") -> bool:
        return (
            self.field == field
            and record_type in self.record_types
            and (not self.item_category or self.item_category == item_category)
            and (not self.source_groups or source_group in self.source_groups)
        )


def field_default_for(
    rules: Iterable[FieldDefaultRule] | None,
    *,
    record_type: str,
    field: str,
    item_category: str = "",
    source_group: str = "",
) -> FieldDefaultRule | None:
    return next(
        (
            rule
            for rule in rules or ()
            if rule.governs(record_type=record_type, field=field, item_category=item_category, source_group=source_group)
        ),
        None,
    )


@dataclass(frozen=True)
class ReportQuantityRule:
    """一种单据在日报里怎么认数量：标记词（正则）后面跟的数字。

    ``stage_markers`` 只在工序已开时才算（表头带 ``stage_words``，或本行出现 ``stage_open``）；
    出现 ``stop_words`` 后本段不再计数。``label_zh`` 用在审核题里。
    """

    record_type: str
    markers: str
    label_zh: str
    stage_markers: str = ""
    stage_open: str = ""
    stop_words: str = ""


@dataclass(frozen=True)
class ReportHeaderScope:
    field: str
    item_category: str
    quantities: tuple[ReportQuantityRule, ...]
    field_label_zh: str = "规格"
    header_pattern: str = _DIMENSIONS
    stage_words: str = ""
    other_item_words: str = ""
    other_item_ends_header: bool = False
    break_words: str = ""
    quantity_words: str = ""

    def quantity_rule(self, record_type: str) -> ReportQuantityRule | None:
        return next((rule for rule in self.quantities if rule.record_type == record_type), None)


def _key(value: Any) -> str:
    return re.sub(r"\s+", "", re.sub(r"[xX×＊]", "*", str(value or "").strip().lower()))


def _hit(pattern: str, line: str) -> bool:
    return bool(pattern) and bool(re.search(pattern, line, re.IGNORECASE))


def _lines(text: Any) -> list[str]:
    return [part.strip() for part in _LINE_SPLIT.split(str(text or ""))]


def header_scoped_values(
    lines: Sequence[str], *, scope: ReportHeaderScope, default: FieldDefaultRule | None = None,
) -> list[tuple[str | None, str]]:
    """逐行给出字段值和依据：stated / conflicting（一行两个表头值）/ header / enterprise_default /
    other_item / ambiguous（分隔或冲突之后）/ ""。"""

    result: list[tuple[str | None, str]] = []
    active: str | None = None
    unclear = False
    for line in lines:
        if _hit(scope.other_item_words, line):
            if scope.other_item_ends_header:
                active, unclear = None, False
            result.append((None, "other_item"))
            continue
        values = _header_keys(line, scope)
        if values:
            active, unclear = (next(iter(values)), False) if len(values) == 1 else (None, True)
            result.append((active, "stated") if active else (None, "conflicting"))
            continue
        if _hit(scope.break_words, line):
            active, unclear = None, True
        if active:
            result.append((active, "header"))
        elif not unclear and default is not None:
            result.append((default.value, "enterprise_default"))
        else:
            result.append((None, "ambiguous" if unclear else ""))
    return result


def attribute_report_quantity(
    texts: Iterable[Any], quantity: int, *, scope: ReportHeaderScope, record_type: str,
    default: FieldDefaultRule | None = None,
) -> list[tuple[str | None, str]]:
    """本数量在日报里出现处的字段值；数量没报出返回 ``[]``，报了但对不上返回 ``[(None, "")]``。"""

    rule = scope.quantity_rule(record_type)
    if rule is None:
        return []
    result: list[tuple[str | None, str]] = []
    reported = False
    for text in texts:
        lines = _lines(text)
        staged = finished = False
        for line, attribution in zip(lines, header_scoped_values(lines, scope=scope, default=default)):
            if attribution[1] in {"stated", "conflicting"}:
                staged, finished = _hit(scope.stage_words, line), False
            elif attribution[1] == "other_item" or _hit(scope.break_words, line):
                staged = finished = False
            if _hit(rule.stop_words, line):
                finished, staged = True, False
            if not finished and rule.stage_open and re.search(rule.stage_open + _NUMBER_AFTER, line):
                staged = True
            marker = rule.markers if not (staged and rule.stage_markers) else f"(?:{rule.markers}|{rule.stage_markers})"
            matches = [] if finished else list(re.finditer(f"(?:{marker})" + _NUMBER_AFTER, line))
            reported = reported or bool(matches)
            result.extend(attribution for match in matches if int(match.group(1)) == quantity)
        # 标错工序或日报里没有这个数，不算来源证据；纯图片来源仍走原有的看图核对。
        reported = reported or any(_hit(scope.quantity_words, line) for line in lines)
    return result or ([(None, "")] if reported else [])


def _header_keys(text: Any, scope: ReportHeaderScope) -> set[str]:
    return {_key(match.group(0)) for match in re.finditer(scope.header_pattern, str(text or ""))}


def _source_group(source_refs: Iterable[str], source_catalog: Mapping[str, Mapping[str, Any]]) -> str:
    groups = {str((source_catalog.get(ref) or {}).get("group_name") or "") for ref in source_refs}
    return next(iter(groups)) if len(groups) == 1 else ""


def fill_report_field(
    candidate: dict[str, Any], source_catalog: Mapping[str, Mapping[str, Any]], *,
    scope: ReportHeaderScope, defaults: Iterable[FieldDefaultRule] = (),
) -> None:
    """模型没写字段时，按表头或企业缺省值补上（只看单条文字来源），并留证据。"""

    record_type = str(candidate.get("record_type") or "")
    refs = candidate.get("source_refs") or []
    if scope.quantity_rule(record_type) is None or len(refs) != 1:
        return
    source = source_catalog.get(refs[0]) or {}
    if source.get("msg_type") != "text":
        return
    default = field_default_for(defaults, record_type=record_type, field=scope.field,
                                item_category=scope.item_category, source_group=str(source.get("group_name") or ""))
    for item in candidate.get("items") or []:
        facts = item.get("facts") or []
        quantity_fact = next((fact for fact in facts if fact.get("field") == "quantity"), {})
        quantity = quantity_fact.get("integer_value") or quantity_fact.get("number_value")
        if not isinstance(quantity, (int, float)) or quantity <= 0:
            continue
        choices = set(attribute_report_quantity([source.get("content")], int(quantity), scope=scope,
                                                record_type=record_type, default=default))
        values = {value for value, _basis in choices}
        if len(values) != 1 or None in values:
            continue
        selected = next(iter(values))
        by_default = {basis for _value, basis in choices} == {"enterprise_default"}
        note = f"来源没写{scope.field_label_zh}，按企业缺省值" if by_default else "日报同消息表头按位置归属"
        fact = next((fact for fact in facts if fact.get("field") == scope.field), None)
        if fact and fact.get("text_value"):
            # 写了不同的值仍是冲突，不覆盖；写了缺省值则补上依据。
            if by_default and _key(fact["text_value"]) == selected:
                fact["semantic_note"] = note
            continue
        if fact is None:
            fact = {"field": scope.field, "value_kind": "text", "text_value": None,
                    "number_value": None, "integer_value": None, "boolean_value": None,
                    "text_values": [], "number_values": [], "integer_values": [], "unit": None,
                    "semantic_note": None}
            facts.append(fact)
            item["facts"] = facts
        fact.update(value_kind="text", text_value=selected, semantic_note=note)
        candidate["uncertainties"] = [
            uncertainty for uncertainty in candidate.get("uncertainties") or []
            if not (uncertainty.get("field") == scope.field and uncertainty.get("kind") == "missing_source"
                    and uncertainty.get("item_ref") in {None, item.get("item_ref")})
        ]
        candidate.setdefault("evidence", []).append({
            "source_ref": refs[0], "field": scope.field, "item_ref": item.get("item_ref"),
            "raw_text": selected, "visible_text": selected,
            "region": f"企业缺省值（来源没写{scope.field_label_zh}）" if by_default else "日报表头及其下数量行",
            "medium": "text", "readability": "readable",
        })


def unproven_report_values(
    payload: Mapping[str, Any], *, scope: ReportHeaderScope, record_type: str, source_texts: Iterable[Any],
    defaults: Iterable[FieldDefaultRule] = (), source_group: str = "",
) -> list[int]:
    """只读核对：哪几行填的值在日报里找不到归属。数量在文字里找不到的（如纯图片）不在此复核。"""

    if scope.quantity_rule(record_type) is None:
        return []
    texts = [text for text in source_texts if str(text or "").strip()]
    if not texts:
        return []
    default = field_default_for(defaults, record_type=record_type, field=scope.field,
                                item_category=scope.item_category, source_group=source_group)
    unproven: list[int] = []
    for index, entry in enumerate(payload.get("entries") or []):
        if not isinstance(entry, dict):
            continue
        value = _key(entry.get(scope.field))
        try:
            quantity = int(entry.get("quantity"))
        except (TypeError, ValueError):
            continue
        if not value or quantity <= 0:
            continue
        attributions = attribute_report_quantity(texts, quantity, scope=scope, record_type=record_type, default=default)
        if attributions and {found for found, _basis in attributions} != {value}:
            unproven.append(index)
    return unproven


def report_scope_risks(
    *, payload: Mapping[str, Any], record_type: str, source_refs: Sequence[str],
    source_catalog: Mapping[str, Mapping[str, Any]], scope: ReportHeaderScope,
    defaults: Iterable[FieldDefaultRule] = (),
) -> list[dict[str, Any]]:
    """归属没证明的行转人工，不删模型读到的值；写入处自己说清是哪一行、哪个数。"""

    texts = [str((source_catalog.get(ref) or {}).get("content") or "") for ref in source_refs]
    indexes = unproven_report_values(payload, scope=scope, record_type=record_type, source_texts=texts,
                                     defaults=defaults, source_group=_source_group(source_refs, source_catalog))
    label = scope.field_label_zh
    risks = []
    for index in indexes:
        entry = payload["entries"][index]
        value = entry[scope.field]
        risks.append({
            "code": "formal_relation_ambiguous",
            "field": f"entries[{index}].{scope.field}",
            "source_refs": list(source_refs),
            "observed_value": {
                scope.field: value,
                "quantity": entry["quantity"],
                "source_value_observed": any(_key(value) in _header_keys(text, scope) for text in texts),
            },
            "formal_context_summary": SCOPE_UNPROVEN,
            "message_zh": f"候选{label}与本次数量的归属尚未确认。",
            "human_action_zh": f"请确认本次数量属于哪种{label}。",
        })
    return risks


def report_scope_renderer(scope: ReportHeaderScope):
    """审核题句式：说清是哪种数量、多少、哪个值。"""

    def renderer(risk: Mapping[str, Any], context: Any):
        from .review_reason_presentation import ReviewRulePresentation

        summary = (risk.get("audit") or {}).get("formal_context_summary") or risk.get("formal_context_summary")
        rule = scope.quantity_rule(str(getattr(context, "record_type", "") or ""))
        if rule is None or risk.get("code") != "formal_relation_ambiguous" or summary != SCOPE_UNPROVEN:
            return None
        observed = risk.get("observed_value") or {}
        value, quantity, label = observed.get(scope.field), observed.get("quantity"), scope.field_label_zh
        if not value or not quantity:
            return None
        reason = (
            f"原消息写有{label}{value}，但尚未确认{rule.label_zh}{quantity}片是否属于该{label}。"
            if observed.get("source_value_observed") is True
            else f"候选{label}{value}的{rule.label_zh}{quantity}片，尚未在原消息中证明该{label}的归属。"
        )
        return ReviewRulePresentation(
            reason,
            f"请确认{rule.label_zh}{quantity}片是否属于{value}；若属于其他{label}，请给出实际{label}。",
            question_intent="evidence_request",
        )

    return renderer
