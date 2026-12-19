"""Reconcile physical return lines with one group of already-posted receipts."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import date
from decimal import Decimal
from typing import Callable, Generic, Iterable, Protocol, Sequence, TypeVar


class Receipt(Protocol):
    @property
    def business_date(self) -> date | None: ...

    @property
    def weight_g(self) -> Decimal | None: ...


R = TypeVar("R", bound=Receipt)


@dataclass(frozen=True)
class MatchedReceipt(Generic[R]):
    items: list[tuple[int, R]]
    business_date: date
    source: tuple[str, int]
    weight_g: Decimal


def _match_group(
    items: Sequence[tuple[int, str | None]],
    receipts: Sequence[R],
    item_number: Callable[[R], str | None],
) -> list[tuple[int, R]] | None:
    if not items or len(items) != len(receipts):
        return None
    remaining = list(receipts)
    matched = []
    for index, number in items:
        expected = str(number or "").strip().upper()
        if expected:
            candidates = [row for row in remaining if str(item_number(row) or "").strip().upper() == expected]
        elif len(items) == 1:
            candidates = remaining
        else:
            return None
        if len(candidates) != 1:
            return None
        row = candidates[0]
        if not str(item_number(row) or "").strip() or row.weight_g is None:
            return None
        matched.append((index, row))
        remaining.remove(row)
    return matched


def match_receipt_groups(
    items: Iterable[tuple[int, str | None]],
    groups: Sequence[Sequence[R]],
    *,
    item_number: Callable[[R], str | None],
    source_key: Callable[[R], tuple[str, int]],
) -> MatchedReceipt[R] | dict[str, int | str]:
    """Return the exact received lines, or the evidence that prevents adoption."""
    if not groups:
        return {"candidate_count": 0}
    ordered = sorted(items, key=lambda item: int(item[0]))
    candidates = []
    for group in groups:
        match = _match_group(ordered, group, item_number)
        if match is not None:
            candidates.append(match)
    if len(candidates) != 1:
        return {"candidate_count": len(candidates)}

    matched = candidates[0]
    dates = {row.business_date for _, row in matched}
    if None in dates or len(dates) != 1:
        return {"reason": "movement_dates_not_exact"}
    sources = {source_key(row) for _, row in matched}
    if len(sources) != 1:
        return {"reason": "movement_sources_not_exact"}
    weight = sum((Decimal(str(row.weight_g)) for _, row in matched), Decimal("0"))
    return MatchedReceipt(matched, next(iter(dates)), next(iter(sources)), weight)
