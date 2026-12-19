from __future__ import annotations

from collections.abc import Iterable
from datetime import date, timedelta


def rolling_dates(*, days: int = 30, end_date: date | None = None) -> list[date]:
    if end_date is None:
        end_date = date.today()
    start_date = end_date - timedelta(days=max(days - 1, 0))
    return [start_date + timedelta(days=offset) for offset in range(days)]


def iso_date(value: date | None) -> str | None:
    return value.isoformat() if value else None


def month_start(value: date | None = None) -> date:
    target = value or date.today()
    return target.replace(day=1)


def month_bucket(value: date | None) -> str | None:
    if value is None:
        return None
    return value.strftime("%Y-%m")


def collapse_top_items(
    items: Iterable[tuple[str | None, float | int]],
    *,
    limit: int = 6,
    other_label: str = "其他",
) -> list[dict]:
    normalized = [
        {"name": (str(name).strip() or "未标注"), "value": float(value or 0)}
        for name, value in items
        if float(value or 0) > 0
    ]
    normalized.sort(key=lambda item: item["value"], reverse=True)
    head = normalized[:limit]
    tail = normalized[limit:]
    if tail:
        head.append({"name": other_label, "value": round(sum(item["value"] for item in tail), 2)})
    return head
