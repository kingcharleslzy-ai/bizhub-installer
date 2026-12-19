"""Registered-question reads for every agent (T-W3).

``platform_query_fact(fact_id, params)`` is the formal "ask a registered
question" entrypoint.  The on-duty console, the three group agents and the
director all used to answer ordinary questions by authoring SQL one query at a
time through old-database SQL; this is the path that replaced that (that SQL tool was removed 2026-11-30).

What this shell does and does not do:

* It validates the ``fact_id`` and ``params`` against the facts the enabled
  modules declare in their manifests (``agent_context.business_facts[]``, read
  through ``RuntimeRegistry.business_facts()``).  There is no second table.
* It calls the fact's declared reader ``entrypoint`` as ``reader(db, **params)``;
  the reader is the declaring module's own read owner.  The platform layer
  authors no SQL and composes no business measure.
* It returns the reader's own payload wrapped with the scope actually queried,
  the official sources, the口径 notes, and freshness (generation time, data
  cutoff, whether the sources include a persisted read model).
"""

from __future__ import annotations

from typing import Any

from backend.modules.platform.agent_runtime.public import installed_agent_host
from backend.timeutils import utc_now

SCHEMA_VERSION = "bizhub.fact_query.v1"

# A source whose name says "already-materialized read model" changes what
# freshness means for the answer, so the envelope reports it instead of
# implying every number was recomputed from base rows. A bare "_v2" suffix is
# NOT such a marker: growth_stage_events_v2 / growth_runs_v2 are raw event
# tables, and labeling them read models misstated their freshness.
_READ_MODEL_MARKERS = ("projection", "snapshot", "read_model", "cache")


class BusinessFactQueryError(ValueError):
    """User-facing fact-query error with a stable code."""

    def __init__(self, code: str, message: str, *, detail: dict[str, Any] | None = None):
        super().__init__(message)
        self.code = code
        self.message = message
        self.detail = dict(detail or {})

    def to_dict(self) -> dict[str, Any]:
        payload = {"error": self.code, "message": self.message}
        payload.update(self.detail)
        return payload


def registered_facts() -> dict[str, dict[str, Any]]:
    """fact_id -> declaration, for the facts the installed Host's modules register."""

    return {str(fact["fact_id"]): fact for fact in installed_agent_host().registry.business_facts()}


def list_queryable_facts() -> list[dict[str, Any]]:
    """Every registered fact; each one has a reader, so platform_query_fact can run it."""

    facts = registered_facts()
    if not facts:
        raise BusinessFactQueryError(
            "business_fact_registry_unavailable",
            "no enabled module registers a business fact",
        )
    return [
        {
            "fact_id": fact_id,
            "title": fact.get("title"),
            "module": fact.get("module"),
            "requires_modules": list(fact.get("requires_modules") or []),
            "tool": fact.get("tool"),
            "queryable": True,
            "params": dict(fact["params"]),
            "example_questions": list(fact.get("example_questions") or []),
            "official_sources": list(fact.get("official_sources") or []),
        }
        for fact_id, fact in facts.items()
    ]


def _validate(fact_id: str, params: dict[str, Any]) -> tuple[dict[str, Any], dict[str, Any]]:
    facts = registered_facts()
    if not facts:
        raise BusinessFactQueryError(
            "business_fact_registry_unavailable",
            "no enabled module registers a business fact",
        )
    normalized = str(fact_id or "").strip()
    fact = facts.get(normalized)
    if fact is None:
        raise BusinessFactQueryError(
            "unknown_fact_id",
            f"unknown fact_id: {normalized or '(empty)'}",
            detail={"known_fact_ids": sorted(facts)},
        )
    shape = {**fact["params"], "example_questions": fact.get("example_questions") or []}
    if params is None:
        params = {}
    if not isinstance(params, dict):
        raise BusinessFactQueryError("invalid_params", "params must be an object")
    allowed = list(shape.get("allowed") or [])
    required = list(shape.get("required") or [])
    unknown = sorted(set(params) - set(allowed))
    if unknown:
        raise BusinessFactQueryError(
            "unknown_params",
            f"unsupported params for '{normalized}': {', '.join(unknown)}",
            detail={
                "allowed_params": allowed,
                "example_params": dict(shape.get("example") or {}),
                "example_questions": list(shape.get("example_questions") or []),
            },
        )
    missing = [
        key
        for key in required
        if key not in params or params[key] is None or params[key] == ""
    ]
    if missing:
        raise BusinessFactQueryError(
            "missing_params",
            f"missing required params for '{normalized}': {', '.join(missing)}",
            detail={
                "required_params": required,
                "allowed_params": allowed,
                "example_params": dict(shape.get("example") or {}),
                "example_questions": list(shape.get("example_questions") or []),
            },
        )
    return fact, dict(params)


def _cache_projection(official_sources: list[str]) -> dict[str, Any]:
    read_models = [
        source
        for source in official_sources
        if any(marker in str(source).lower() for marker in _READ_MODEL_MARKERS)
    ]
    return {
        "in_process_cache": False,
        "reads_persisted_read_model": bool(read_models),
        "read_model_sources": read_models,
        "note": (
            "结果来自这次调用的模块只读 reader；命中的持久化投影/快照表按其自身刷新节奏更新。"
            if read_models
            else "结果来自这次调用的模块只读 reader，没有进程内缓存，也没有经过持久化投影表。"
        ),
    }


def _scope_projection(params: dict[str, Any], fact: dict[str, Any]) -> dict[str, Any]:
    scope = {key: value for key, value in params.items() if value not in (None, "")}
    scope["module"] = fact.get("module")
    if fact.get("page"):
        scope["page"] = fact.get("page")
    return scope


def _ignored_conditions(
    sent_params: dict[str, Any], reported_params: dict[str, Any]
) -> list[dict[str, Any]]:
    """Value-level conditions the caller sent but the reader dropped.

    Keys are already hard-rejected by ``_validate`` when they are unknown, so
    the only silent loss left is a value the reader normalized away or nulled
    (for example an empty ``spec`` the reader reports as ``None``). Readers
    that report no params at all keep the caller's view untouched.
    """

    if not reported_params:
        return []
    ignored: list[dict[str, Any]] = []
    for key, sent in sent_params.items():
        if sent is None:
            continue
        effective = reported_params.get(key)
        if effective is None or effective == "":
            ignored.append({"key": key, "sent": sent, "effective": effective})
    return ignored


async def run_fact_query(db: Any, *, fact_id: str, params: dict[str, Any]) -> dict[str, Any]:
    """Run one registered fact and return the scoped, sourced, dated envelope."""

    fact, normalized_params = _validate(fact_id, params)
    normalized_id = str(fact["fact_id"])
    reader = installed_agent_host().registry.resolve_symbol(str(fact["entrypoint"]))
    try:
        result = await reader(db, **normalized_params)
    except Exception as exc:
        result = {"status": "error", "message": str(exc)}
    if not isinstance(result, dict):
        raise BusinessFactQueryError(
            "business_fact_invalid_result",
            f"fact '{normalized_id}' did not return a tool payload",
        )
    status = str(result.get("status") or "")
    if status == "error":
        raise BusinessFactQueryError(
            "business_fact_read_failed",
            str(result.get("message") or f"fact '{normalized_id}' read failed"),
            detail={"fact_id": normalized_id, "params": normalized_params},
        )
    official_sources = [
        str(source)
        for source in (result.get("sources") or fact.get("official_sources") or [])
    ]
    generated_at = str(result.get("generated_at") or utc_now().isoformat())
    reported_params = dict(result.get("params") or {})
    params_effective = reported_params or dict(normalized_params)
    data_as_of = result.get("data_as_of")
    envelope: dict[str, Any] = {
        "schema_version": SCHEMA_VERSION,
        "fact_id": normalized_id,
        "title": fact.get("title"),
        "module": fact.get("module"),
        "tool": str(fact.get("tool") or ""),
        "status": status or "ok",
        "scope": _scope_projection(params_effective, fact),
        "params_effective": params_effective,
        "ignored_conditions": _ignored_conditions(normalized_params, reported_params),
        "official_sources": official_sources,
        "forbidden_sources": list(fact.get("forbidden_sources") or []),
        # The reader's own summary keys are the registered measures; the fact's
        # notes are the口径 explanation. The platform shell restates neither.
        "measures": dict(result.get("summary") or {}),
        "units_note": str(fact.get("notes") or ""),
        "message": result.get("message"),
        "generated_at": generated_at,
        # The reader's real data cutoff, or explicit null when it has none;
        # generated_at above is only the envelope generation moment.
        "data_as_of": str(data_as_of) if data_as_of else None,
        "cache": _cache_projection(official_sources),
        "live_fetch_executed": True,
    }
    if "payload" in result:
        envelope["payload"] = result.get("payload")
    else:
        envelope["rows"] = list(result.get("rows") or [])
    return envelope
