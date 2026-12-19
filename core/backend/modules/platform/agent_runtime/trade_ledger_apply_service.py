from __future__ import annotations

import inspect
from functools import lru_cache
from typing import Any
from sqlalchemy.ext.asyncio import AsyncSession
from backend.modules.platform.agent_runtime.public import (
    installed_agent_host, require_trade_record_module_enabled,
)
from backend.modules.platform.agent_runtime.original_source_read import SourceMessage
from backend.modules.platform.agent_runtime.trade_ledger_apply_registry import resolve
from backend.modules.platform.agent_runtime.trade_ledger_apply_shared import (  # noqa: F401
    _to_date,
    _to_int,
    resolve_message_business_date,
)


async def _apply_ignore_payload(**_kwargs: Any) -> dict[str, Any]:
    return {"type": "ignore", "created": 0, "skipped": 1}


_LOCAL_HANDLERS = {
    "ignore": _apply_ignore_payload,
}


@lru_cache(maxsize=None)
def _accepts_confirmed_correction(handler: Any) -> bool:
    """写入口是否声明了"人工确认的更正"参数（已切单据内核的类型声明，其余不收）。"""

    try:
        return "confirmed_correction" in inspect.signature(handler).parameters
    except (TypeError, ValueError):
        return False


async def apply_trade_ledger_result(
    *,
    record_type: str,
    payload: dict,
    message: SourceMessage,
    db: AsyncSession,
    source_kind: str = "trade_ledger_agent",
    confirmed_correction: bool | None = None,
    owner_confirmation: dict[str, Any] | None = None,
    semantic_observations: bool = False,
    dry_run: bool = False,
    owner_semantic_version: int | None = None,
) -> dict:
    """``confirmed_correction``：本次是新的人工答复确认的更正（智能体写入分派声明）；
    交给声明了该参数的写入口，由它带进单据命令（内核据此放行历史单据上的人工更正）。"""

    registry = installed_agent_host().registry
    require_trade_record_module_enabled(record_type, registry=registry)
    key = str(record_type or "").strip()
    handler = _LOCAL_HANDLERS.get(key) or resolve(key, registry=registry)
    if handler is None:
        return {
            "type": record_type,
            "created": 0,
            "error": f"unsupported_record_type:{record_type}",
        }
    extra = (
        {"confirmed_correction": confirmed_correction}
        if confirmed_correction is not None and _accepts_confirmed_correction(handler)
        else {}
    )
    if owner_confirmation is not None and "owner_confirmation" in inspect.signature(handler).parameters:
        extra["owner_confirmation"] = owner_confirmation
    if "semantic_observations" in inspect.signature(handler).parameters:
        extra["semantic_observations"] = semantic_observations
    if owner_semantic_version is not None and "owner_semantic_version" in inspect.signature(handler).parameters:
        extra["owner_semantic_version"] = owner_semantic_version
    if dry_run:
        parameter = inspect.signature(handler).parameters.get("dry_run")
        if parameter is None or parameter.kind not in {
            inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY,
        }:
            raise ValueError(f"trade_handler_query_only_unsupported:{key}")
        extra["dry_run"] = True
    return await handler(
        payload=payload,
        message=message,
        db=db,
        source_kind=source_kind,
        **extra,
    )
