"""Read-only business-detail projection from the selected document Owner's declaration."""
from __future__ import annotations

import logging
from typing import Any, Iterable, Mapping, Sequence

from ..quantity_parser import canonical_decimal_text, parse_measure
from .catalog import document_catalog
from .contracts import ItemDimension, ItemKindDisplay

logger = logging.getLogger(__name__)

_MAX_ROWS = 8


def _number_cell(value: Any, unit: str, *, context: str) -> str:
    target = unit if unit in {"g", "kg"} else ("count" if unit in {"片", "块", "件"} else None)
    text = canonical_decimal_text(parse_measure(value, target_unit=target))
    if text is None:
        logger.warning("document_display_invalid_number:%s", context)
        return f"{value}（原文）"
    return f"{text} {unit}" if unit else text


def _dimension_cell(dimension: ItemDimension, row: Mapping[str, Any], *, context: str) -> str:
    value = row.get(dimension.field)
    if value is None or value == "" or isinstance(value, (dict, list, tuple)):
        return ""
    if dimension.format is not None:
        return dimension.format(value)
    row_unit = str(row.get(dimension.unit_field) or "").strip() if dimension.unit_field else ""
    unit = row_unit or dimension.unit
    if dimension.unit or dimension.unit_field:
        return _number_cell(value, unit, context=f"{context}:{dimension.field}")
    return str(value)


def _table(title: str, columns: Sequence[ItemDimension], rows: Sequence[Mapping[str, Any]], *, context: str) -> dict[str, Any] | None:
    """有值才出列：任何一行有值的列才保留（所有行一起看，不按第一行猜）。"""

    cells = {column.field: [_dimension_cell(column, row, context=context) for row in rows] for column in columns}
    kept = [column for column in columns if any(cells[column.field])]
    if not kept:
        return None
    projected = [[cells[column.field][index] for column in kept] for index in range(len(rows))]
    projected = [row for row in projected if any(row)]
    return {"title": title, "columns": [column.label for column in kept],
            "rows": projected[:_MAX_ROWS], "more": max(0, len(projected) - _MAX_ROWS)}


def item_lines_tables(
    rows: Iterable[Mapping[str, Any]],
    *,
    doc_type: str = "",
    title: str = "业务明细",
    leading: Sequence[ItemDimension] = (),
    trailing: Sequence[ItemDimension] = (),
    unclassified: Sequence[ItemDimension] = (),
) -> list[dict[str, Any]]:
    """按物品类型出明细表：每种物品只显示它自己的维度，有值才显示。

    一张单里有几种物品就出几张表（标题带物品名）；判不出物品类型的行按调用方给的
    ``unclassified`` 字段原样显示（不猜、不丢行）。
    """

    catalog = document_catalog()
    groups: dict[str, tuple[ItemKindDisplay | None, list[Mapping[str, Any]]]] = {}
    for row in rows:
        if not isinstance(row, Mapping):
            continue
        kind = catalog.item_kind_of(doc_type, row)
        if kind is not None and kind.derive is not None:
            row = {**kind.derive(row), **{key: value for key, value in row.items() if value not in (None, "")}}
        groups.setdefault(kind.item_kind if kind else "", (kind, []))[1].append(row)
    tables: list[dict[str, Any]] = []
    for kind, kind_rows in groups.values():
        excluded = kind.excluded_fields if kind else frozenset()
        middle = kind.dimensions if kind else tuple(unclassified)
        columns = tuple(column for column in (*leading, *middle, *trailing) if column.field not in excluded)
        label = f"{title} · {kind.label}" if kind is not None and len(groups) > 1 else title
        table = _table(label, columns, kind_rows, context=doc_type or title)
        if table:
            tables.append(table)
    return tables


def document_facts_tables(doc_type: str, body: Mapping[str, Any], *, title: str = "业务明细") -> list[dict[str, Any]]:
    """单据明细：Owner 声明的字段按声明顺序；其中属于物品的字段换成该物品自己的维度。

    表头字段作为每行默认值、行内覆盖。一个字段是“物品字段”，当且仅当它是这类单据
    登记的某种物品的维度；其余字段（操作人、客户、目标规格……）照 Owner 声明显示。
    """

    catalog = document_catalog()
    spec = catalog.spec_for(doc_type)
    if spec is None or not spec.display_fields:
        logger.warning("document_display_undeclared:%s", doc_type)
        return [{"title": title, "columns": ["提示"], "rows": [["该类单据未声明展示字段"]], "more": 0}]
    header = body.get("header") or {}
    base = {**body, **header}
    lines = [line for line in body.get("lines") or [] if isinstance(line, Mapping)]
    rows = [{**base, **line} for line in lines] if lines else [base]
    kinds = [catalog.item_kinds[kind] for kind in spec.item_kinds if kind in catalog.item_kinds]
    item_fields = {
        field
        for kind in kinds
        for field in (*(dimension.field for dimension in kind.dimensions),
                      *(dimension.unit_field for dimension in kind.dimensions if dimension.unit_field),
                      *kind.excluded_fields)
    }

    def owner_field(field: str) -> ItemDimension:
        return ItemDimension(field=field, label=spec.field_labels_zh[field],
                             unit=spec.display_numeric_units.get(field, "") if field in spec.display_numeric_units else "")

    numeric = set(spec.display_numeric_units)
    first_item = next((index for index, field in enumerate(spec.display_fields) if field in item_fields), None)
    if first_item is None:
        columns = [_numeric_aware(owner_field(field), field in numeric) for field in spec.display_fields]
        table = _table(title, columns, rows, context=doc_type)
        return [table] if table else []
    others = [_numeric_aware(owner_field(field), field in numeric)
              for field in spec.display_fields if field not in item_fields]
    leading = [column for column in others if spec.display_fields.index(column.field) < first_item]
    trailing = [column for column in others if spec.display_fields.index(column.field) > first_item]
    declared_items = [_numeric_aware(owner_field(field), field in numeric)
                      for field in spec.display_fields if field in item_fields]
    return item_lines_tables(rows, doc_type=doc_type, title=title, leading=leading, trailing=trailing,
                             unclassified=declared_items)


def _numeric_aware(dimension: ItemDimension, numeric: bool) -> ItemDimension:
    """Owner 声明为数值的字段即使单位为空也按数值显示（金额、无单位数量）。"""

    if not numeric or dimension.unit:
        return dimension
    return ItemDimension(field=dimension.field, label=dimension.label,
                         format=lambda value, field=dimension.field: _number_cell(value, "", context=field))
