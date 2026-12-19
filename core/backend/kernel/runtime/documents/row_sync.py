"""行差量物化的统一行对齐：先稳定行身份，再内容键。"""

from __future__ import annotations

from typing import Any, Callable, Iterable, Mapping

from .contracts import DocumentKernelError

# 行快照里的稳定行身份：``[表名, 行号]``，指向本行派生自的物化行（不进 digest/行键）。
SOURCE_ROW_KEY = "source_row"


def carried_row_ref(line: Any) -> tuple[str, int] | None:
    """一行携带的行身份；没有或形状不对返回 ``None``。"""

    value = line.get(SOURCE_ROW_KEY) if isinstance(line, Mapping) else None
    if isinstance(value, (list, tuple)) and len(value) == 2:
        row_id = value[1]
        if (isinstance(row_id, int) and not isinstance(row_id, bool)) or (
            isinstance(row_id, str) and row_id.isdecimal()
        ):
            try:
                return str(value[0]), int(row_id)
            except ValueError:
                return None
    return None


def match_prior_rows(
    lines: Iterable[Mapping[str, Any]],
    prior_rows: Iterable[Any],
    *,
    table: str,
    key: Callable[[Any], Any],
) -> list[tuple[Any, bool]]:
    """每条新行配到的既有物化行：``(行, 是否按行身份)``，``(None, ...)`` = 新建。

    先按 ``source_row`` 指到的行号认领（内容归一不影响对齐），再按内容键匹配；
    配过的行不重复配。调用方按返回顺序就地更新/新建/删除。
    """

    lines, rows = list(lines), list(prior_rows)
    by_id = {int(row.id): row for row in rows}
    by_key: dict[Any, list[Any]] = {}
    for row in rows:
        by_key.setdefault(key(row), []).append(row)
    taken: set[int] = set()
    matches: list[tuple[Any, bool]] = [(None, False) for _ in lines]
    for index, line in enumerate(lines):
        ref = carried_row_ref(line)
        if line.get(SOURCE_ROW_KEY) is None:
            continue
        if ref is None or ref[0] != table or ref[1] not in by_id or ref[1] in taken:
            raise DocumentKernelError("row_not_in_document", str(line[SOURCE_ROW_KEY]))
        taken.add(ref[1])
        matches[index] = (by_id[ref[1]], True)
    for index, line in enumerate(lines):
        if matches[index][0] is not None:
            continue
        candidates = [row for row in by_key.get(key(line), []) if int(row.id) not in taken]
        if len(candidates) > 1:
            raise DocumentKernelError("row_identity_ambiguous", table, refs=[int(row.id) for row in candidates])
        if candidates:
            row = candidates[0]
            taken.add(int(row.id))
            matches[index] = (row, False)
    return matches


__all__ = ["SOURCE_ROW_KEY", "carried_row_ref", "match_prior_rows"]
