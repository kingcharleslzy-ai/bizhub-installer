"""Blind visual field verification for targeted single-field image recheck."""

from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from decimal import Decimal, InvalidOperation
import json
import logging
import re
from pathlib import Path
from typing import Any, Callable, Protocol
import unicodedata

from jsonschema import Draft202012Validator, ValidationError

from backend.kernel.runtime.public import (
    is_crystal_id,
    normalize_crystal_label_id,
    parse_furnace_list,
    waybill_prefixes,
)
from .business_agent_registry import (
    VISUAL_VERIFICATION_VERSION,
    get_runtime_record_spec,
    runtime_fingerprint,
    stable_json,
)
from .business_agent_visual_views import create_model_requested_region_view
from .cliproxy_agent_client import (
    CliproxyAgentError,
    build_cliproxy_request_metadata,
    call_cliproxy_responses,
)
from .execution import current_execution_budget
from .kimi_agent_client import call_kimi_chat_completions
from .local_image_normalize_service import prepare_agent_semantic_overview_local_path
from .semantic_fact_helpers import PARTY_NAME_FIELD_ROLES


class VisualModelConfig(Protocol):
    base_url: str
    api_key: str
    model: str
    reasoning_effort: str
    image_detail: str
    timeout_seconds: int
    transport_max_attempts: int
    provider: str
    region_tools_enabled: bool
    fallback_provider: str | None
    fallback_base_url: str | None
    fallback_api_key: str | None
    fallback_model: str | None


logger = logging.getLogger(__name__)

COMPACT_IDENTIFIER_FIELD_TOKENS = (
    "tracking",
    "invoice",
    "reference",
    "po_number",
    "packing_slip",
    "item_code",
)
HIGH_RISK_FIELD_TOKENS = (
    "crystal",
    "furnace",
    "quantity",
    "count",
    "weight",
    "price",
    "amount",
    "invoice",
    "tracking",
    "item_code",
    "po_number",
    "packing_slip",
    "purpose",
)
PAYMENT_IDENTITY_FIELDS = {
    "procurement_payment_evidence": {"item_name", "payer_name", "supplier_name", "reference_no"},
    "sales_payment": {"customer_name", "reference_no"},
}
_LITERAL_TEXT_FIELDS = frozenset(
    {
        "contract_no", "contract_number", "customer_order_no", "invoice_no", "invoice_number",
        "item_code", "mail_no", "order_no", "packing_slip_no", "po_no", "po_number",
        "reference_no", "shipment_no", "shipment_num", "tracking_no", "waybill_no",
        *PARTY_NAME_FIELD_ROLES,
        "item_name", "material_name", "product_name", "spec",
    }
)
FURNACE_LIST_FIELD_TOKENS = ("furnace",)
MAX_MODEL_REQUESTED_REGIONS_PER_CALL = 4
TARGETED_SOURCE_LITERAL_ZOOM_REREAD_POLICY = "targeted_source_literal_zoom_reread.v1"
SCALAR_NUMERIC_FIELD_TOKENS = (
    "weight",
    "price",
    "amount",
    "quantity",
    "count",
    "tax_rate",
)
INDEX_RE = re.compile(r"\[\d+\]")


class BusinessAgentVisualVerificationError(RuntimeError):
    """Visual model protocol/transport failure; never a business Review."""

    def __init__(
        self,
        message: str,
        *,
        category: str,
        retryable: bool = True,
        model_call_count: int = 0,
    ) -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.model_call_count = max(0, int(model_call_count))


@dataclass(frozen=True)
class VisualVerificationResultV1:
    schema_version: str
    performed: bool
    blind_reads: tuple[dict[str, Any], ...]
    risks: tuple[dict[str, Any], ...]
    usage: dict[str, int]
    model_call_count: int
    runtime_fingerprint: str
    technical_failures: tuple[dict[str, Any], ...] = ()
    failed_candidate_refs: tuple[str, ...] = ()
    skipped_candidate_refs: tuple[str, ...] = ()
    model_routes: tuple[dict[str, Any], ...] = ()
    source_forms: tuple[dict[str, Any], ...] = ()
    observation_fingerprints: dict[str, str] = field(default_factory=dict)

    def to_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "performed": self.performed,
            "blind_reads": list(self.blind_reads),
            "risks": list(self.risks),
            "usage": self.usage,
            "model_call_count": self.model_call_count,
            "runtime_fingerprint": self.runtime_fingerprint,
            "technical_failures": list(self.technical_failures),
            "failed_candidate_refs": list(self.failed_candidate_refs),
            "skipped_candidate_refs": list(self.skipped_candidate_refs),
            "model_routes": list(self.model_routes),
            "source_forms": list(self.source_forms),
            "observation_fingerprints": dict(self.observation_fingerprints),
        }


@dataclass(frozen=True)
class _VisualProviderConfig:
    provider: str
    base_url: str
    api_key: str
    model: str


@dataclass(frozen=True)
class _VisualProviderCall:
    response: Any
    model_call_count: int
    route: dict[str, Any]


TECHNICAL_VISUAL_FALLBACK_CATEGORIES = frozenset(
    {
        "model_auth_error",
        "model_auth_unavailable",
        "model_quota_exhausted",
        "model_overloaded",
        "model_rate_limited",
        "model_transport",
        "model_response_error",
    }
)
PROVIDER_UNSUPPORTED_SCHEMA_KEYWORDS = frozenset({"uniqueItems"})


def normalize_field_path(value: Any) -> str:
    return INDEX_RE.sub("[]", str(value or "").strip()).casefold()


def _is_allowed_recheck_field(*, record_type: Any, field: str, source_text_only: bool) -> bool:
    normalized = normalize_field_path(field)
    leaf = normalized.rsplit(".", 1)[-1]
    rt = str(record_type or "").strip()
    if source_text_only:
        return normalized == "source_text"
    if normalized == "source_text":
        return False
    if rt == "growth_daily_log" and leaf == "crystal_type":
        return False
    if any(token in normalized for token in HIGH_RISK_FIELD_TOKENS):
        return True
    if leaf in PAYMENT_IDENTITY_FIELDS.get(rt, ()):
        return True
    if rt in {"sales_invoice", "procurement_invoice"} and normalized in {"seller_name", "buyer_name"}:
        return True
    return leaf in _LITERAL_TEXT_FIELDS


def _has_image(source: dict[str, Any]) -> bool:
    return bool(source.get("image_local_path") or source.get("image_paths"))


def _verified_source_form_proof(source_ref: str, source: dict[str, Any]) -> dict[str, Any] | None:
    proof = source.get("source_form_verification") or {}
    if (
        proof.get("verification_kind") != "independent_blind_original"
        or proof.get("source_ref") != source_ref
        or not source.get("source_sha256")
        or proof.get("source_sha256") != source["source_sha256"]
        or not proof.get("media_sha256s")
        or set(proof["media_sha256s"]) != set(source.get("media_sha256s") or [])
    ):
        return None
    return proof


def verified_source_form(source_ref: str, source: dict[str, Any]) -> str:
    """Only Host text or an independent original-image read grants authority."""
    if (
        source.get("msg_type") == "text"
        and not source.get("media_sha256s")
        and not _has_image(source)
        and (source.get("source_text") or source.get("content"))
    ):
        return "pure_text"
    proof = _verified_source_form_proof(source_ref, source)
    if proof is None:
        return "unknown"
    form = proof.get("source_form")
    if form == "typed_image" and (
        proof.get("contains_physical_reproduction") is not False
        or proof.get("readability") != "readable"
        or not str(proof.get("visible_text") or "").strip()
    ):
        return "unknown"
    return form if form in {"physical_photo", "typed_image"} else "unknown"


def _canonical_decimal_token(token: str) -> str | None:
    value = str(token or "").strip()
    if not value:
        return None
    if "," in value and "." in value:
        return value.replace(",", "")
    if "," not in value:
        return value
    groups = value.split(",")
    if any(not group.isdigit() for group in groups):
        return None
    if len(groups) > 2:
        if all(len(group) == 3 for group in groups[1:]):
            return "".join(groups)
        return "".join(groups[:-1]) + "." + groups[-1]
    before, after = groups
    if len(after) == 3 and 1 <= len(before) <= 3:
        return before + after
    return before + "." + after


def _numbers(value: Any) -> tuple[Decimal, ...]:
    output: list[Decimal] = []
    for token in re.findall(r"\d+(?:(?:[.,]\d+)+)?", unicodedata.normalize("NFKC", str(value or ""))):
        canonical = _canonical_decimal_token(token)
        if canonical is None:
            return ()
        try:
            output.append(Decimal(canonical))
        except InvalidOperation:
            return ()
    return tuple(output)


def _ascii_letters(value: Any) -> str:
    return "".join(re.findall(r"[a-z]+", unicodedata.normalize("NFKC", str(value or "")).casefold()))


def _crystal_type_token(value: Any) -> str:
    match = re.search(r"[a-z][a-z0-9]{1,7}", unicodedata.normalize("NFKC", str(value or "")).casefold())
    return match.group(0) if match is not None else ""


def _compact_identifier(value: Any) -> str:
    return re.sub(r"[^a-z0-9]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold())


def _crystal_id_key(value: Any) -> str | None:
    identity = normalize_crystal_label_id(value)
    return identity if is_crystal_id(identity, exact=True) else None


def _tracking_key(value: Any) -> str:
    compact = _compact_identifier(value)
    for prefix in waybill_prefixes():
        rest = compact[len(prefix) :]
        if compact.startswith(prefix.casefold()) and rest.isdigit():
            return rest
    return compact


def _item_code_key(value: Any) -> tuple[str, ...] | None:
    text = unicodedata.normalize("NFKC", str(value or "")).casefold()
    codes = tuple(re.findall(r"[a-z]+\d+(?:-\d+)*", text))
    numbered = tuple(re.findall(r"(?<![a-z0-9.])(\d+)\s*#", text))
    if numbered:
        return tuple(f"{int(code)}#" for code in numbered) if not codes and len(numbered) == 1 else None
    return codes if len(codes) == 1 else None


_IDENTIFIER_FIELD_KEYS: tuple[tuple[Any, Callable[[Any], Any]], ...] = (
    (lambda field: field.endswith("crystal_id"), _crystal_id_key),
    (lambda field: "tracking" in field, _tracking_key),
    (lambda field: "item_code" in field, _item_code_key),
    (lambda field: any(token in field for token in COMPACT_IDENTIFIER_FIELD_TOKENS), _compact_identifier),
    (lambda field: any(token in field for token in FURNACE_LIST_FIELD_TOKENS), parse_furnace_list),
)


def _identifier_field_key(normalized_field: str) -> Callable[[Any], Any] | None:
    return next((key for matches, key in _IDENTIFIER_FIELD_KEYS if matches(normalized_field)), None)


def _values_equal(primary: Any, blind: Any, *, field: str = "") -> bool:
    normalized_field = normalize_field_path(field).casefold()
    identifier_key = _identifier_field_key(normalized_field)
    if identifier_key is not None:
        primary_key = identifier_key(primary)
        return bool(primary_key) and primary_key == identifier_key(blind)
    if normalized_field.endswith("commercial_purpose"):
        def purpose(value: Any) -> str:
            normalized = unicodedata.normalize("NFKC", str(value or "")).strip().casefold()
            if normalized in {"sale", "free_sample", "test", "replacement", "unknown"}:
                return normalized
            if any(marker in normalized for marker in ("免费试用", "免费", "赠样", "样品")):
                return "free_sample"
            if any(marker in normalized for marker in ("补发", "补货", "替换")):
                return "replacement"
            if any(marker in normalized for marker in ("测试", "试用")):
                return "test"
            if "销售" in normalized:
                return "sale"
            return ""

        primary_purpose = purpose(primary)
        return bool(primary_purpose and primary_purpose == purpose(blind))
    if normalized_field.endswith("crystal_type"):
        primary_type = _crystal_type_token(primary)
        return bool(primary_type and primary_type == _crystal_type_token(blind))
    primary_numbers = _numbers(primary)
    blind_numbers = _numbers(blind)
    if primary_numbers and blind_numbers:
        if primary_numbers != blind_numbers:
            return False
        if any(token in normalized_field for token in SCALAR_NUMERIC_FIELD_TOKENS):
            return True
        primary_letters = _ascii_letters(primary)
        blind_letters = _ascii_letters(blind)
        if primary_letters and blind_letters and primary_letters != blind_letters:
            return False
        return True
    normalize = lambda value: re.sub(
        r"[\s#＃,，。:：;；()（）\[\]【】]+", "", unicodedata.normalize("NFKC", str(value or "")).casefold()
    )
    return normalize(primary) == normalize(blind)


def _strict_object(properties: dict[str, Any]) -> dict[str, Any]:
    return {"type": "object", "additionalProperties": False, "properties": properties, "required": list(properties)}


def _growth_stage_binding_values() -> tuple[str, ...]:
    spec = get_runtime_record_spec("growth_daily_log")
    if spec is None:
        return ()
    stage = (
        (((spec.facts_schema.get("properties") or {}).get("entries") or {}).get("items") or {})
        .get("properties", {})
        .get("stage", {})
    )
    return tuple(value for value in stage.get("enum") or () if isinstance(value, str))


def _blind_output_schema(targets: list[dict[str, Any]]) -> dict[str, Any]:
    target_refs = [str(item["target_ref"]) for item in targets]
    return _strict_object(
        {
            "schema_version": {"type": "string", "const": VISUAL_VERIFICATION_VERSION},
            "blind_reads": {
                "type": "array",
                **({} if target_refs else {"maxItems": 0}),
                "items": _strict_object(
                    {
                        "target_ref": {"type": "string", **({"enum": target_refs} if target_refs else {})},
                        "read_value": {"type": ["string", "null"]},
                        "visible_text": {"type": ["string", "null"]},
                        "region": {"type": ["string", "null"]},
                        "stage_binding": {
                            "type": ["string", "null"],
                            "enum": [*_growth_stage_binding_values(), "unknown", None],
                        },
                        "hand_marked": {"type": ["boolean", "null"]},
                        "excluded_token_indices": {
                            "type": "array",
                            "maxItems": 32,
                            "uniqueItems": True,
                            "items": {"type": "integer", "minimum": 0},
                        },
                        "readability": {"type": "string", "enum": ["readable", "partially_readable", "unreadable"]},
                    }
                ),
            },
            "technical_notes": {"type": "array", "items": {"type": "string"}},
        }
    )


def _provider_schema(node: Any) -> Any:
    if isinstance(node, dict):
        return {k: _provider_schema(v) for k, v in node.items() if k not in PROVIDER_UNSUPPORTED_SCHEMA_KEYWORDS}
    if isinstance(node, list):
        return [_provider_schema(v) for v in node]
    return node


def _provider_request(kwargs: dict[str, Any]) -> dict[str, Any]:
    text_format = kwargs.get("text_format")
    if not isinstance(text_format, dict) or not isinstance(text_format.get("schema"), dict):
        return kwargs
    return {**kwargs, "text_format": {**text_format, "schema": _provider_schema(text_format["schema"])}}


def _visual_provider_config(model_config: VisualModelConfig, *, fallback: bool = False) -> _VisualProviderConfig | None:
    if fallback:
        provider = str(getattr(model_config, "fallback_provider", None) or "").strip().casefold()
        if not provider:
            return None
        return _VisualProviderConfig(
            provider=provider,
            base_url=str(getattr(model_config, "fallback_base_url", None) or "").strip(),
            api_key=str(getattr(model_config, "fallback_api_key", None) or "").strip(),
            model=str(getattr(model_config, "fallback_model", None) or "").strip(),
        )
    return _VisualProviderConfig(
        provider=str(getattr(model_config, "provider", "cliproxy") or "cliproxy").strip().casefold(),
        base_url=str(model_config.base_url or "").strip(),
        api_key=str(model_config.api_key or "").strip(),
        model=str(model_config.model or "").strip(),
    )


def _call_visual_provider(provider: _VisualProviderConfig, **kwargs: Any) -> Any:
    kwargs = _provider_request(kwargs)
    if provider.provider == "cliproxy":
        return call_cliproxy_responses(base_url=provider.base_url, api_key=provider.api_key, model=provider.model, **kwargs)
    if provider.provider == "kimi":
        return call_kimi_chat_completions(base_url=provider.base_url, api_key=provider.api_key, model=provider.model, **kwargs)
    raise CliproxyAgentError(f"visual_provider_unsupported:{provider.provider}", category="runtime_configuration", retryable=False)


def _call_visual_with_technical_fallback(*, model_config: VisualModelConfig, request_kwargs: dict[str, Any]) -> _VisualProviderCall:
    primary = _visual_provider_config(model_config)
    assert primary is not None
    fallback = _visual_provider_config(model_config, fallback=True)
    try:
        response = _call_visual_provider(primary, **request_kwargs)
    except CliproxyAgentError as primary_exc:
        primary_calls = max(1, int(getattr(primary_exc, "attempts_used", 0) or 0))
        from .agent_model_routing import is_timeout_failure, per_use_fallback_allowed

        if (
            fallback is None
            or primary_exc.category not in TECHNICAL_VISUAL_FALLBACK_CATEGORIES
            or not per_use_fallback_allowed(fallback.model, timed_out=is_timeout_failure(primary_exc))
        ):
            primary_exc.attempts_used = primary_calls
            raise
        logger.warning(
            "business_agent_visual_fallback primary_provider=%s primary_model=%s fallback_provider=%s fallback_model=%s category=%s",
            primary.provider, primary.model, fallback.provider, fallback.model, primary_exc.category,
        )
        try:
            response = _call_visual_provider(fallback, **request_kwargs)
        except CliproxyAgentError as fallback_exc:
            fallback_calls = max(1, int(getattr(fallback_exc, "attempts_used", 0) or 0))
            fallback_exc.attempts_used = primary_calls + fallback_calls
            raise fallback_exc from primary_exc
        return _VisualProviderCall(
            response=response,
            model_call_count=primary_calls + 1,
            route={
                "primary_provider": primary.provider, "primary_model": primary.model,
                "used_provider": fallback.provider, "used_model": fallback.model,
                "fallback_used": True, "fallback_trigger": primary_exc.category,
            },
        )
    return _VisualProviderCall(
        response=response,
        model_call_count=1,
        route={
            "primary_provider": primary.provider, "primary_model": primary.model,
            "used_provider": primary.provider, "used_model": primary.model,
            "fallback_used": False, "fallback_trigger": None,
        },
    )


def _usage(response: Any) -> dict[str, int]:
    usage = response.usage
    details = usage.get("input_tokens_details")
    if not isinstance(details, dict):
        details = usage.get("prompt_tokens_details")
    return {
        "input_tokens": int(usage.get("input_tokens") or usage.get("prompt_tokens") or 0),
        "output_tokens": int(usage.get("output_tokens") or usage.get("completion_tokens") or 0),
        "cached_tokens": int((details or {}).get("cached_tokens") or 0),
    }


def _ordered_images(*, targets: list[dict[str, Any]], source_catalog: dict[str, dict[str, Any]]) -> tuple[list[Path], list[dict[str, Any]]]:
    paths: list[Path] = []
    image_rows: list[dict[str, Any]] = []
    for source_ref in dict.fromkeys(item["source_ref"] for item in targets):
        source = source_catalog[source_ref]
        raw_paths: list[Any] = []
        if source.get("image_local_path"):
            raw_paths.append(source["image_local_path"])
        raw_paths.extend(source.get("image_paths") or [])
        selected: list[Path] = []
        seen: set[Path] = set()
        for raw_path in raw_paths:
            candidate = Path(str(raw_path)).resolve()
            if candidate in seen or not candidate.is_file():
                continue
            seen.add(candidate)
            selected.append(candidate)
        if not selected:
            raise BusinessAgentVisualVerificationError(
                f"blind_visual_source_missing:{source_ref}", category="source_media_unavailable", retryable=False,
            )
        view_by_path = {
            str(Path(str(item.get("path"))).resolve()): item
            for item in source.get("image_views") or []
            if isinstance(item, dict) and item.get("path")
        }
        overview_path = Path(str(source["image_local_path"])).resolve() if source.get("image_local_path") else selected[0]
        for candidate in selected:
            paths.append(candidate)
            view = view_by_path.get(str(candidate)) or {}
            row: dict[str, Any] = {
                "source_ref": source_ref,
                "input_image_order": len(paths),
                "view_kind": view.get("view_kind") or ("overview" if candidate == overview_path else "derived_focus"),
                "position_hint": view.get("position_hint"),
            }
            for key in (
                "crop_box_normalized", "label_positions", "target_ref", "requested_crop_box_normalized",
                "request_reason", "detected_label_count", "expected_label_count", "label_coverage_complete",
                "source_window_coverage_complete", "window_page_index", "window_page_count",
                "window_crop_boxes_normalized",
            ):
                if view.get(key) is not None:
                    row[key] = view[key]
            image_rows.append(row)
    return paths, image_rows


def _request_source_regions_tool(targets: list[dict[str, Any]]) -> dict[str, Any]:
    target_refs = [str(item["target_ref"]) for item in targets]
    source_refs = sorted({str(item["source_ref"]) for item in targets})
    return {
        "type": "function",
        "name": "request_source_regions",
        "description": "仅当完整原图在 high detail 下仍无法可靠辨认某个 target 时，请求当前原图的坐标区域；简单清晰页面不得请求裁图。",
        "strict": True,
        "parameters": {
            "type": "object",
            "additionalProperties": False,
            "properties": {
                "requests": {
                    "type": "array",
                    "minItems": 1,
                    "maxItems": MAX_MODEL_REQUESTED_REGIONS_PER_CALL,
                    "items": _strict_object(
                        {
                            "target_ref": {"type": "string", "enum": target_refs},
                            "source_ref": {"type": "string", "enum": source_refs},
                            "crop_box_normalized": {
                                "type": "array", "minItems": 4, "maxItems": 4,
                                "items": {"type": "number", "minimum": 0, "maximum": 1},
                            },
                            "reason": {"type": "string", "minLength": 1, "maxLength": 160},
                        }
                    ),
                }
            },
            "required": ["requests"],
        },
    }


def _parse_requested_regions(*, function_calls: tuple[dict[str, Any], ...], targets: list[dict[str, Any]]) -> list[dict[str, Any]]:
    if len(function_calls) != 1:
        raise BusinessAgentVisualVerificationError("blind_visual_region_tool_call_count_invalid", category="model_tool_protocol", retryable=False, model_call_count=1)
    call = function_calls[0]
    if str(call.get("name") or "") != "request_source_regions":
        raise BusinessAgentVisualVerificationError("blind_visual_region_tool_name_invalid", category="model_tool_protocol", retryable=False, model_call_count=1)
    tool = _request_source_regions_tool(targets)
    try:
        payload = json.loads(str(call.get("arguments") or ""))
        Draft202012Validator(tool["parameters"]).validate(payload)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise BusinessAgentVisualVerificationError(f"blind_visual_region_tool_arguments_invalid:{exc}", category="model_tool_protocol", retryable=False, model_call_count=1) from exc
    target_index = {str(item["target_ref"]): item for item in targets}
    requests: list[dict[str, Any]] = []
    seen: set[tuple[str, str, tuple[float, ...]]] = set()
    for raw in payload["requests"]:
        target_ref, source_ref = str(raw["target_ref"]), str(raw["source_ref"])
        region_key = (target_ref, source_ref, tuple(float(v) for v in raw["crop_box_normalized"]))
        if region_key in seen or source_ref != str(target_index[target_ref]["source_ref"]):
            raise BusinessAgentVisualVerificationError("blind_visual_region_tool_scope_invalid", category="model_tool_protocol", retryable=False, model_call_count=1)
        seen.add(region_key)
        requests.append({
            "target_ref": target_ref, "source_ref": source_ref,
            "crop_box_normalized": [float(v) for v in raw["crop_box_normalized"]],
            "reason": str(raw["reason"]).strip(),
        })
    return requests


async def _with_model_requested_region_views(*, source_catalog: dict[str, dict[str, Any]], requests: list[dict[str, Any]], visual_view_dir: Path) -> dict[str, dict[str, Any]]:
    output = {key: dict(value) for key, value in source_catalog.items()}
    for index, request in enumerate(requests, 1):
        source_ref = str(request["source_ref"])
        source = output[source_ref]
        original = Path(str(source.get("image_original_path") or source.get("image_local_path") or "")).resolve()
        if not original.is_file():
            raise BusinessAgentVisualVerificationError(f"blind_visual_region_source_missing:{source_ref}", category="source_media_unavailable", retryable=False, model_call_count=1)
        safe_ref = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(request["target_ref"])).strip("-.") or f"region-{index}"
        try:
            view = await asyncio.to_thread(
                create_model_requested_region_view,
                source_path=original, output_dir=visual_view_dir, output_stem=f"{index:02d}-{safe_ref}",
                crop_box_normalized=request["crop_box_normalized"],
            )
        except ValueError as exc:
            raise BusinessAgentVisualVerificationError(f"blind_visual_region_creation_failed:{exc}", category="model_tool_protocol", retryable=False, model_call_count=1) from exc
        view["target_ref"] = request["target_ref"]
        view["request_reason"] = request["reason"]
        source.setdefault("image_paths", []).append(view["path"])
        source.setdefault("image_views", []).append(view)
    return output


def _decode_visual_response(*, response: Any, output_schema: dict[str, Any], targets: list[dict[str, Any]]) -> tuple[dict[str, Any], dict[str, dict[str, Any]]]:
    try:
        payload = json.loads(str(response.text or ""))
        for row in payload.get("blind_reads") or []:
            row.setdefault("stage_binding", None)
            row.setdefault("hand_marked", None)
            row.setdefault("excluded_token_indices", [])
        Draft202012Validator(output_schema).validate(payload)
    except (json.JSONDecodeError, ValidationError) as exc:
        raise BusinessAgentVisualVerificationError(f"blind_visual_contract_invalid:{exc}", category="model_contract", retryable=False, model_call_count=1) from exc
    expected = {str(item["target_ref"]) for item in targets}
    actual: dict[str, dict[str, Any]] = {}
    for item in payload["blind_reads"]:
        key = str(item["target_ref"])
        if key not in expected or key in actual:
            raise BusinessAgentVisualVerificationError("blind_visual_target_set_invalid", category="model_contract", retryable=False, model_call_count=1)
        actual[key] = item
    if set(actual) != expected:
        raise BusinessAgentVisualVerificationError("blind_visual_target_coverage_missing", category="model_contract", retryable=False, model_call_count=1)
    return payload, actual


def _targeted_reread_budget_available(model_config: Any) -> bool:
    budget = current_execution_budget()
    if budget is None:
        return True
    return budget.remaining() > float(getattr(model_config, "timeout_seconds", 0) or 0)


async def _reread_target_through_zoomed_region_view(
    *,
    agent_name: str,
    target: dict[str, Any],
    source_ref: str,
    source: dict[str, Any],
    zoom_box: list[float],
    visual_view_dir: Path,
    model_config: VisualModelConfig,
    run_mode: str,
    request_id: str | None,
    queue_wait_seconds: float,
    view_ordinal: int,
) -> tuple[_VisualProviderCall, dict[str, Any], dict[str, Any]]:
    original = Path(str(source.get("image_original_path") or source.get("image_local_path") or "")).resolve()
    if not original.is_file():
        raise BusinessAgentVisualVerificationError(f"blind_visual_zoom_region_source_missing:{source_ref}", category="source_media_unavailable", retryable=False, model_call_count=0)
    safe_ref = re.sub(r"[^A-Za-z0-9_.-]+", "-", str(target.get("target_ref") or "")).strip("-.") or f"zoom-{view_ordinal}"
    try:
        view = await asyncio.to_thread(
            create_model_requested_region_view,
            source_path=original, output_dir=visual_view_dir, output_stem=f"zoom-{view_ordinal:02d}-{safe_ref}",
            crop_box_normalized=zoom_box,
        )
    except ValueError as exc:
        raise BusinessAgentVisualVerificationError(f"blind_visual_zoom_region_creation_failed:{exc}", category="model_tool_protocol", retryable=False, model_call_count=0) from exc
    image_row = {
        "source_ref": source_ref, "input_image_order": 1, "view_kind": view["view_kind"],
        "position_hint": view["position_hint"], "crop_box_normalized": view["crop_box_normalized"],
        "requested_crop_box_normalized": view["requested_crop_box_normalized"],
        "target_ref": str(target.get("target_ref") or ""), "request_reason": "targeted reread before review",
    }
    image_paths, image_rows = [view["path"]], [image_row]
    source_text_only = target.get("source_text_only") is True
    if source_text_only:
        image_paths.insert(0, str(original))
        image_row["input_image_order"] = 2
        image_rows.insert(0, {"source_ref": source_ref, "input_image_order": 1, "view_kind": "original_page", "target_ref": str(target.get("target_ref") or "")})
    instructions = (
        "你是 BizHub 的独立盲读员。本轮只提供唯一 target 的原图或放大区域视图，"
        "只看该图逐字读取该字段值；数字串必须逐位核对，保留全部位数和"
        "前导零，不得猜测，不得参考任何主读值、数据库候选或业务结局。"
        "看不清返回 unreadable。严格按 JSON Schema 输出，每个 target_ref "
        "恰好返回一次。"
    )
    if source_text_only:
        instructions += (
            "本目标是完整原页字面文字：第一张是同源原页，第二张仅供澄清局部。"
            "必须结合原页保留完整全文、表头、各行对应关系和单位，不得把放大区域"
            "单独作为整页结果；局部仍不清楚就保持unreadable，不猜测或换算。"
        )
    output_schema = _blind_output_schema([target])
    request_kwargs: dict[str, Any] = {
        "instructions": instructions,
        "prompt": stable_json({"contract": VISUAL_VERIFICATION_VERSION, "images": image_rows, "targets": [target]}),
        "image_paths": image_paths,
        "reasoning_effort": model_config.reasoning_effort,
        "image_detail": model_config.image_detail,
        "timeout_seconds": model_config.timeout_seconds,
        "stream": True,
        "tools": [],
        "tool_choice": "none",
        "parallel_tool_calls": False,
        "text_format": {"type": "json_schema", "name": "business_agent_visual_verification", "strict": True, "schema": output_schema},
        "metadata": build_cliproxy_request_metadata(
            agent_id=agent_name, agent_role="business_agent_semantic_visual_verifier",
            run_mode=run_mode, request_id=request_id,
            extra={"runtime_fingerprint": runtime_fingerprint(), "call_purpose": "blind_visual_verification_zoom_reread", "queue_wait_seconds": queue_wait_seconds},
        ),
        "transport_max_attempts": max(1, int(model_config.transport_max_attempts)),
        "purpose": "blind_visual_verification_zoom_reread",
    }
    try:
        call = await asyncio.to_thread(_call_visual_with_technical_fallback, model_config=model_config, request_kwargs=request_kwargs)
    except CliproxyAgentError as exc:
        raise BusinessAgentVisualVerificationError(str(exc), category=exc.category, retryable=exc.retryable, model_call_count=max(1, int(getattr(exc, "attempts_used", 0) or 0))) from exc
    _, actual = _decode_visual_response(response=call.response, output_schema=output_schema, targets=[target])
    return call, actual[str(target["target_ref"])], view


async def _prepare_overviews(*, targets: list[dict[str, Any]], source_catalog: dict[str, dict[str, Any]], visual_view_dir: Path | None) -> dict[str, dict[str, Any]]:
    if visual_view_dir is None or not targets:
        return source_catalog
    output = dict(source_catalog)
    for source_ref in dict.fromkeys(str(item.get("source_ref") or "") for item in targets):
        if not source_ref or source_ref not in source_catalog:
            continue
        source = dict(source_catalog[source_ref])
        existing_paths = [str(p) for p in ([source.get("image_local_path")] + list(source.get("image_paths") or [])) if p]
        overview = next((Path(p).resolve() for p in existing_paths if Path(p).is_file()), None)
        if overview is None:
            continue
        safe = re.sub(r"[^A-Za-z0-9_.-]+", "-", source_ref) + "-semantic"
        transport = Path(await asyncio.to_thread(prepare_agent_semantic_overview_local_path, overview, output_dir=visual_view_dir, output_stem=safe) or overview).resolve()
        focus_views = [
            dict(v) for v in source.get("image_views") or []
            if isinstance(v, dict) and str(v.get("view_kind") or "") in {"detected_label_focus", "detected_label_atlas", "source_window_atlas"}
            and v.get("path") and Path(str(v["path"])).is_file()
        ]
        source["image_original_path"] = str(overview)
        source["image_local_path"] = str(transport)
        source["image_paths"] = [str(transport)] + [str(v["path"]) for v in focus_views]
        source["image_views"] = [{"path": str(transport), "view_kind": "overview"}, *focus_views]
        output[source_ref] = source
    return output


async def verify_business_agent_visual_fields(
    *,
    agent_name: str,
    observation: dict[str, Any],
    source_catalog: dict[str, dict[str, Any]],
    model_config: VisualModelConfig,
    queue_wait_seconds: float = 0.0,
    request_id: str | None = None,
    run_mode: str = "live",
    allowed_source_refs: set[str] | None = None,
    source_role: str | None = None,
    visual_view_dir: Path | None = None,
    party_alias_canonical_map: dict[str, int] | None = None,
    corroboration_fields: frozenset[tuple[str, str, str]] = frozenset(),
) -> VisualVerificationResultV1:
    """Blind-read targeted extraction fields (used by single-field source image recheck)."""
    del source_role, party_alias_canonical_map, corroboration_fields
    if run_mode not in {"live", "shadow"}:
        raise ValueError(f"invalid business agent run mode: {run_mode}")
    targets: list[dict[str, Any]] = []
    for raw in observation.get("extraction_targets") or []:
        if not isinstance(raw, dict) or raw.get("target_kind") != "extract_missing":
            continue
        source_ref = str(raw.get("source_ref") or "").strip()
        field_raw = str(raw.get("field") or "").strip()
        source_text_only = raw.get("source_text_only") is True
        if (
            not source_ref
            or source_ref not in source_catalog
            or not _has_image(source_catalog[source_ref])
            or not field_raw
            or not _is_allowed_recheck_field(
                record_type=raw.get("record_type"), field=field_raw, source_text_only=source_text_only,
            )
        ):
            continue
        if allowed_source_refs is not None and source_ref not in allowed_source_refs:
            continue
        target = dict(raw)
        if source_text_only and normalize_field_path(field_raw) == "source_text":
            target["source_text_only"] = True
            target["reading_instruction"] = (
                "这是只读原文证据，不是Owner字段校验或补值。按原页面阅读顺序逐字抄录"
                "可见文字，保留表格栏名、对应行、页眉页脚及手写注记，不能遗漏数量的"
                "限定文字。read_value与visible_text保留原文，不换算数量、不推断业务结论、"
                "不使用库存或候选值。注明原文区域；看不清的文字在原位置标为[无法辨认]，"
                "并返回unreadable。"
            )
        targets.append(target)
    if not targets:
        return VisualVerificationResultV1(
            schema_version=VISUAL_VERIFICATION_VERSION, performed=False, blind_reads=(), risks=(),
            usage={"input_tokens": 0, "output_tokens": 0, "cached_tokens": 0},
            model_call_count=0, runtime_fingerprint=runtime_fingerprint(),
        )
    prepared = await _prepare_overviews(targets=targets, source_catalog=source_catalog, visual_view_dir=visual_view_dir)
    image_paths, image_rows = _ordered_images(targets=targets, source_catalog=prepared)
    prompt_payload: dict[str, Any] = {"contract": VISUAL_VERIFICATION_VERSION, "images": image_rows, "targets": targets}
    instructions = (
        "你是 BizHub 的独立盲读员。只看本轮图片，逐个读取 targets 指定字段。"
        "你看不到主读值、数据库候选或业务结局；不得猜测，不得输出 Review 建议。"
        "overview 是默认且权威的完整页面视图；简单、清晰、内容稀疏的图片应直接完成读取，"
        "只有在完整原图确实无法可靠看清某个 target 时，才可调用 request_source_regions 请求局部放大区域。"
        "target_kind=extract_missing 表示主读没有该值，只按图面返回该字段本身，不得补充解释或借用相邻字段。"
        "看不清时 read_value=null 且 readability=unreadable。严格按 JSON Schema 输出，每个 target_ref 恰好返回一次。"
    )
    output_schema = _blind_output_schema(targets)
    request_tools = [_request_source_regions_tool(targets)] if (visual_view_dir is not None and bool(getattr(model_config, "region_tools_enabled", True))) else []
    request_kwargs: dict[str, Any] = {
        "instructions": instructions,
        "prompt": stable_json(prompt_payload),
        "image_paths": image_paths,
        "reasoning_effort": model_config.reasoning_effort,
        "image_detail": model_config.image_detail,
        "timeout_seconds": model_config.timeout_seconds,
        "stream": True,
        "tools": request_tools,
        "tool_choice": "auto" if request_tools else "none",
        "parallel_tool_calls": False,
        "text_format": {"type": "json_schema", "name": "business_agent_visual_verification", "strict": True, "schema": output_schema},
        "metadata": build_cliproxy_request_metadata(
            agent_id=agent_name, agent_role="business_agent_semantic_visual_verifier",
            run_mode=run_mode, request_id=request_id,
            extra={"runtime_fingerprint": runtime_fingerprint(), "call_purpose": "blind_visual_verification", "queue_wait_seconds": queue_wait_seconds},
        ),
        "transport_max_attempts": max(1, int(model_config.transport_max_attempts)),
        "purpose": "blind_visual_verification",
    }
    model_routes: list[dict[str, Any]] = []
    model_call_count = 0
    try:
        first_call = await asyncio.to_thread(_call_visual_with_technical_fallback, model_config=model_config, request_kwargs=request_kwargs)
    except CliproxyAgentError as exc:
        raise BusinessAgentVisualVerificationError(str(exc), category=exc.category, retryable=exc.retryable, model_call_count=max(1, int(getattr(exc, "attempts_used", 0) or 0))) from exc
    response = first_call.response
    model_call_count += first_call.model_call_count
    model_routes.append(first_call.route)
    responses = [response]
    if response.function_calls:
        requests = _parse_requested_regions(function_calls=response.function_calls, targets=targets)
        if visual_view_dir is None:
            raise BusinessAgentVisualVerificationError("blind_visual_region_tool_unavailable", category="model_tool_protocol", retryable=False, model_call_count=1)
        prepared = await _with_model_requested_region_views(source_catalog=prepared, requests=requests, visual_view_dir=visual_view_dir)
        image_paths, image_rows = _ordered_images(targets=targets, source_catalog=prepared)
        followup_kwargs = {
            **request_kwargs,
            "prompt": stable_json({**prompt_payload, "images": image_rows, "requested_regions": requests}),
            "image_paths": image_paths, "tools": [], "tool_choice": "none",
            "metadata": build_cliproxy_request_metadata(
                agent_id=agent_name, agent_role="business_agent_semantic_visual_verifier",
                run_mode=run_mode, request_id=request_id,
                extra={"runtime_fingerprint": runtime_fingerprint(), "call_purpose": "blind_visual_verification_region_followup", "queue_wait_seconds": queue_wait_seconds},
            ),
            "purpose": "blind_visual_verification_region_followup",
        }
        try:
            followup_call = await asyncio.to_thread(_call_visual_with_technical_fallback, model_config=model_config, request_kwargs=followup_kwargs)
        except CliproxyAgentError as exc:
            raise BusinessAgentVisualVerificationError(str(exc), category=exc.category, retryable=exc.retryable, model_call_count=model_call_count + max(1, int(getattr(exc, "attempts_used", 0) or 0))) from exc
        response = followup_call.response
        model_call_count += followup_call.model_call_count
        model_routes.append(followup_call.route)
        responses.append(response)
        if response.function_calls:
            raise BusinessAgentVisualVerificationError("blind_visual_region_tool_repeated", category="model_tool_protocol", retryable=False, model_call_count=model_call_count)
    try:
        _, actual = _decode_visual_response(response=response, output_schema=output_schema, targets=targets)
    except BusinessAgentVisualVerificationError as primary_exc:
        fallback = _visual_provider_config(model_config, fallback=True)
        route = model_routes[-1]
        if fallback is None or route.get("fallback_used") is True:
            primary_exc.model_call_count = model_call_count
            raise
        try:
            response = await asyncio.to_thread(_call_visual_provider, fallback, **request_kwargs)
        except CliproxyAgentError as fallback_exc:
            raise BusinessAgentVisualVerificationError(str(fallback_exc), category=fallback_exc.category, retryable=fallback_exc.retryable, model_call_count=model_call_count + max(1, int(getattr(fallback_exc, "attempts_used", 0) or 0))) from primary_exc
        model_call_count += 1
        responses.append(response)
        model_routes[-1] = {**route, "used_provider": fallback.provider, "used_model": fallback.model, "fallback_used": True, "fallback_trigger": "model_contract"}
        try:
            _, actual = _decode_visual_response(response=response, output_schema=output_schema, targets=targets)
        except BusinessAgentVisualVerificationError as fallback_exc:
            fallback_exc.model_call_count = model_call_count
            raise

    target_index = {str(item["target_ref"]): item for item in targets}
    reads: list[dict[str, Any]] = []
    risks: list[dict[str, Any]] = []
    for ordinal, target_ref in enumerate(sorted(actual), 1):
        target = target_index[target_ref]
        source_ref = str(target["source_ref"])
        field_name = str(target["field"])
        blind = actual[target_ref]
        read: dict[str, Any] = {
            **blind,
            "source_ref": source_ref, "field": field_name, "semantic_field": target.get("semantic_field"),
            "candidate_ref": target.get("candidate_ref"), "item_ref": target.get("item_ref"),
            "target_kind": "extract_missing", "optional": bool(target.get("optional")),
            "primary_readability": None, "primary_fact_value": None, "primary_raw_value": None, "values_match": None,
        }
        reads.append(read)
        if not target.get("optional") and (blind["readability"] == "unreadable" or blind.get("read_value") is None):
            risk = {
                "code": "visual_value_unreadable", "field": field_name, "source_refs": [source_ref],
                "candidate_ref": target.get("candidate_ref"),
                "observed_value": {"primary": None, "blind": blind.get("read_value")},
                "formal_context_summary": None, "message_zh": f"独立盲读无法看清必要字段 {field_name}。",
            }
            if visual_view_dir is not None and _targeted_reread_budget_available(model_config):
                try:
                    call, zoom_read, view = await _reread_target_through_zoomed_region_view(
                        agent_name=agent_name, target=target, source_ref=source_ref, source=prepared[source_ref],
                        zoom_box=[0.0, 0.0, 1.0, 1.0], visual_view_dir=visual_view_dir, model_config=model_config,
                        run_mode=run_mode, request_id=request_id, queue_wait_seconds=queue_wait_seconds, view_ordinal=ordinal,
                    )
                    model_call_count += call.model_call_count
                    responses.append(call.response)
                    model_routes.append(call.route)
                    value = zoom_read.get("read_value")
                    if zoom_read.get("readability") == "readable" and value not in (None, ""):
                        read["readability"] = "readable"
                        read["read_value"] = value
                        read["visible_text"] = zoom_read.get("visible_text")
                        read["region"] = zoom_read.get("region") or read.get("region")
                        read["resolution_policy"] = TARGETED_SOURCE_LITERAL_ZOOM_REREAD_POLICY
                        read["zoom_reread"] = {
                            "first_read_value": blind.get("read_value"), "zoom_read_value": value,
                            "crop_box_normalized": view["crop_box_normalized"],
                            "requested_crop_box_normalized": view["requested_crop_box_normalized"],
                        }
                        continue
                except BusinessAgentVisualVerificationError as exc:
                    model_call_count += max(0, int(exc.model_call_count or 0))
            risks.append(risk)

    return VisualVerificationResultV1(
        schema_version=VISUAL_VERIFICATION_VERSION,
        performed=True,
        blind_reads=tuple(reads),
        risks=tuple(risks),
        usage={k: sum(_usage(r)[k] for r in responses) for k in ("input_tokens", "output_tokens", "cached_tokens")},
        model_call_count=model_call_count,
        runtime_fingerprint=runtime_fingerprint(),
        model_routes=tuple(model_routes),
    )
