"""This module's registered business facts (``agent_context.business_facts[]``) and the one reader payload shape.

Every fact reader, generic or customer, returns ``fact_payload(...)``:
``platform_query_fact`` wraps it, the director renders it. The shape lives
here because this is the lowest platform module every reader may import.
"""

from __future__ import annotations

from typing import Any

FACT_MAX_ROWS = 20
# Director tables (present_view) may show more rows than the planner sees; the
# extra rows never reach a model (query_sdk strips DISPLAY_ONLY_KEYS).
FACT_DISPLAY_MAX_ROWS = 200


def fact_payload(
    *,
    tool: str,
    params: dict[str, Any],
    summary: dict[str, Any] | None = None,
    rows: list[dict[str, Any]] | None = None,
    sources: list[str] | None = None,
    status: str | None = None,
    message: str | None = None,
    data_as_of: str | None = None,
) -> dict[str, Any]:
    row_list = rows or []
    final_status = status or ("ok" if (summary or row_list) else "empty")
    payload = {
        "status": final_status,
        "tool": tool,
        "params": params,
        "summary": summary or {},
        "rows": row_list[:FACT_MAX_ROWS],
        "sources": sources or [],
        "message": message,
    }
    if len(row_list) > FACT_MAX_ROWS:
        payload["rows_display"] = row_list[:FACT_DISPLAY_MAX_ROWS]
        payload["rows_display_truncated"] = len(row_list) > FACT_DISPLAY_MAX_ROWS
    if data_as_of is not None:
        # The reader's real data cutoff. Readers without one stay silent so the
        # fact-query envelope reports an explicit null instead of guessing.
        payload["data_as_of"] = data_as_of
    return payload


_WORK_ITEM_PARAMS = frozenset({"offset", "limit", "category", "requires_judgment", "item_key", "execution_status"})


async def read_company_work_items(db, **params) -> dict[str, Any]:
    """``company_work_items``, scoped to the Host caller's grants, never a fact param.

    读取和网页相同的原生待办及读单待审。"""

    from .public import read_work_queue
    from .read_scope import allowed_read_modules

    if set(params) - _WORK_ITEM_PARAMS:
        raise ValueError("unknown company work items parameter")
    offset, limit = int(params.get("offset", 0)), int(params.get("limit", 60))
    if offset < 0 or not 1 <= limit <= 200:
        raise ValueError("invalid work items pagination")
    payload = await read_work_queue(db, offset=offset, limit=limit, allowed_modules=allowed_read_modules(),
        category=params.get("category"), requires_judgment=params.get("requires_judgment"), item_key=params.get("item_key"),
        execution_status=params.get("execution_status", "open"))
    return fact_payload(tool="company_work_items_read", params=params,
        summary={key: value for key, value in payload.items() if key != "items"},
        rows=payload["items"], sources=list(payload["completeness"]),
        status="ok" if payload["total"] is not None else "partial", data_as_of=payload["data_as_of"])


async def read_current_attention(db, **params) -> dict[str, Any]:
    """``current_anomalies_and_attention``: the shared current/retained projection for every agent reader."""

    from .public import read_work_queue

    if params:
        raise ValueError("current_attention_summary accepts no params")
    queue = await read_work_queue(db, include_operational=False)
    items = list(queue.get("items") or [])
    visible = [row for row in items if row.get("kind") in {"anomaly", "attention"}]
    returned = min(len(visible), FACT_MAX_ROWS)
    return fact_payload(
        tool="current_attention_summary",
        params={},
        summary={
            "current_anomaly_count": queue.get("counts", {}).get("anomaly"),
            "retained_attention_count": queue.get("counts", {}).get("attention"),
            "generated_at": queue.get("generated_at"),
            "completeness": {
                key: queue.get("completeness", {}).get(key)
                for key in ("anomaly", "attention")
            },
            "truncated": bool(queue.get("truncated")),
            "returned": returned,
            "total_rows": len(visible),
            "rows_truncated": len(visible) > FACT_MAX_ROWS,
        },
        rows=visible[:FACT_MAX_ROWS],
        sources=["ERPNext ToDo"],
        status="ok" if all(
            (queue.get("completeness", {}).get(key) or {}).get("status") == "ok"
            for key in ("anomaly", "attention")
        ) else "partial",
        message="已按统一投影分别返回当前异常与持续关注。",
    )
