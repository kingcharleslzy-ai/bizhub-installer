"""单据前序关联完整性：写入预览（``intake``）时按目录 ``required_links`` 核对前序引用。"""

from __future__ import annotations

from typing import Any, Iterable, Sequence

from .contracts import DocumentTypeSpec, PostedMove, RequiredLink, Violation

RELATION_KINDS = ("returns", "pairs_with", "derived_from")


def missing_links(
    spec: DocumentTypeSpec, moves: Iterable[Any], relation_kinds: Iterable[str]
) -> list[tuple[RequiredLink, Any]]:
    """移动（计划的 ``MoveLine`` 或已过账的 ``PostedMove``）里没连上声明前序的 (声明, 移动)。"""

    kinds = set(relation_kinds)
    return [
        (link, move)
        for move in moves
        for link in spec.required_links
        if link.applies(move.from_location) and link.key not in kinds
        and move.refs.get(link.ref_key or link.key) is None
        # Already-posted rows may carry the original per-move key. Planned
        # moves must carry the current proof supplied by their Owner.
        and not (isinstance(move, PostedMove) and link.ref_key and link.key not in RELATION_KINDS
                 and move.refs.get(link.key) is not None)
    ]


def link_violations(spec: DocumentTypeSpec, relations: Iterable[Any], planned: Sequence[Any]) -> list[Violation]:
    return [
        Violation(
            invariant="link",
            code="formal_relation_missing",
            item_kind=move.item_kind,
            item_key=move.item_key,
            detail=f"没连上{link.label_zh}",
            mode="review",
            risk_code="formal_relation_ambiguous",
        )
        for link, move in missing_links(spec, planned, {relation.kind for relation in relations})
    ]


__all__ = [
    "link_violations",
    "missing_links",
]
