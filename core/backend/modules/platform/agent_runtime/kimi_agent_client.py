"""Kimi Code transport for fixed-contract Business Agent model calls."""

from __future__ import annotations

import asyncio
import base64
import json
import logging
import mimetypes
from pathlib import Path
import time
from typing import Any

import httpx

from backend.modules.platform.agent_runtime.execution import ExecutionBudgetError, bounded_request, current_execution_budget
from .cliproxy_agent_client import (
    CliproxyAgentError,
    CliproxyAgentResponse,
    UNTRUSTED_INPUT_PREAMBLE,
    _record_direct_call,
    classify_cliproxy_failure,
    normalize_cliproxy_metadata,
    should_retry_cliproxy_immediately,
)
from .heavy_agent_admission_service import (
    KIMI_API_MODEL_REQUEST_LANE,
    acquire_model_request_slot,
)


logger = logging.getLogger(__name__)

KIMI_CODE_MODELS = frozenset({"k3.1-pro", "k3", "k3-256k"})
KIMI_WRITE_TIMEOUT_SECONDS = 300.0
KIMI_QUOTA_EXHAUSTED_CATEGORY = "model_quota_exhausted"


def classify_kimi_failure(
    detail: str,
    *,
    status_code: int | None = None,
) -> tuple[str, bool]:
    """Separate Kimi Code 5-hour quota exhaustion (HTTP 403) from auth errors."""

    if status_code == 403:
        error_type = ""
        try:
            error = json.loads(detail or "")
            if isinstance(error, dict) and isinstance(error.get("error"), dict):
                error_type = str(error["error"].get("type") or "")
        except (json.JSONDecodeError, TypeError):
            error_type = ""
        if (
            error_type == "access_terminated_error"
            or "usage limit" in str(detail or "").lower()
        ):
            return KIMI_QUOTA_EXHAUSTED_CATEGORY, False
    return classify_cliproxy_failure(detail, status_code=status_code)


def _image_data_url(path: Path) -> str:
    mime_type, _ = mimetypes.guess_type(str(path))
    encoded = base64.b64encode(path.read_bytes()).decode("ascii")
    return f"data:{mime_type or 'image/jpeg'};base64,{encoded}"


def _chat_response_format(
    text_format: dict[str, Any] | None,
) -> dict[str, Any]:
    if not isinstance(text_format, dict):
        return {"type": "json_object"}
    if text_format.get("type") != "json_schema":
        return dict(text_format)
    return {
        "type": "json_schema",
        "json_schema": {
            "name": str(
                text_format.get("name") or "bizhub_agent_output"
            ),
            "strict": bool(text_format.get("strict", True)),
            "schema": dict(text_format.get("schema") or {}),
        },
    }


def build_kimi_chat_payload(
    *,
    model: str,
    prompt: str,
    instructions: str | None,
    image_paths: list[Path] | None,
    reasoning_effort: str | None,
    text_format: dict[str, Any] | None,
    metadata: dict[str, Any] | None,
) -> dict[str, Any]:
    trusted_instructions = str(instructions or "").strip()
    user_text = str(prompt or "")
    if trusted_instructions:
        user_text = (
            f"{UNTRUSTED_INPUT_PREAMBLE}\n\n"
            f"--- BEGIN UNTRUSTED BUSINESS INPUT ---\n{user_text}"
        )
    user_content: list[dict[str, Any]] = [
        {"type": "text", "text": user_text}
    ]
    for path in image_paths or []:
        user_content.append(
            {
                "type": "image_url",
                "image_url": {"url": _image_data_url(Path(path))},
            }
        )
    messages: list[dict[str, Any]] = []
    if trusted_instructions:
        messages.append(
            {"role": "system", "content": trusted_instructions}
        )
    messages.append({"role": "user", "content": user_content})
    request_id = str((metadata or {}).get("request_id") or "").strip()
    payload: dict[str, Any] = {
        "model": model,
        "messages": messages,
        "reasoning_effort": str(reasoning_effort or "high"),
        "response_format": _chat_response_format(text_format),
        "max_completion_tokens": 32768,
        "stream": False,
    }
    if request_id:
        payload["prompt_cache_key"] = request_id
    return payload


async def _post_kimi_request(url: str, **kwargs: Any) -> httpx.Response:
    async with httpx.AsyncClient(trust_env=False) as client:
        return await client.post(url, **kwargs)


def call_kimi_chat_completions(
    *,
    base_url: str,
    api_key: str,
    model: str,
    prompt: str = "",
    instructions: str | None = None,
    image_paths: list[Path] | None = None,
    reasoning_effort: str | None = None,
    text_format: dict[str, Any] | None = None,
    timeout_seconds: float = 900,
    metadata: dict[str, Any] | None = None,
    purpose: str | None = None,
    transport_max_attempts: int = 1,
    **kwargs: Any,
) -> CliproxyAgentResponse:
    """Call Kimi without changing the verifier's prompt, schema or images."""

    deadline = time.monotonic() + max(0.0, float(timeout_seconds))
    budget = current_execution_budget()
    if budget is not None:
        deadline = min(deadline, budget.deadline, time.monotonic() + budget.remaining())
    if model not in KIMI_CODE_MODELS:
        raise CliproxyAgentError(
            f"unsupported_kimi_model:{model}",
            category="runtime_configuration",
        )
    if not str(api_key or "").strip():
        raise CliproxyAgentError(
            "missing_kimi_code_api_key",
            category="model_auth_error",
            retryable=False,
        )
    if kwargs.get("input_items") is not None:
        raise CliproxyAgentError(
            "kimi_input_items_not_supported",
            category="runtime_configuration",
        )
    if kwargs.get("tools") not in (None, []):
        raise CliproxyAgentError(
            "kimi_tools_not_supported",
            category="runtime_configuration",
        )
    if kwargs.get("tool_choice") not in (None, "none"):
        raise CliproxyAgentError(
            "kimi_tool_choice_not_supported",
            category="runtime_configuration",
        )
    payload = build_kimi_chat_payload(
        model=model,
        prompt=prompt,
        instructions=instructions,
        image_paths=image_paths,
        reasoning_effort=reasoning_effort,
        text_format=text_format,
        metadata=metadata,
    )
    normalized_metadata = normalize_cliproxy_metadata(metadata)
    attempts = max(1, min(int(transport_max_attempts or 1), 2))
    for attempt in range(1, attempts + 1):
        started_at = time.monotonic()
        owner = ":".join(
            item
            for item in (
                normalized_metadata.get("agent_id"),
                str(
                    purpose
                    or normalized_metadata.get("call_purpose")
                    or "request"
                ),
                normalized_metadata.get("request_id"),
                f"kimi-attempt-{attempt}",
            )
            if item
        )
        try:
            if budget is not None:
                budget.check()
            admission_options = {"deadline": deadline}
            if budget is not None:
                admission_options["cancel_event"] = budget.cancel_event
            with acquire_model_request_slot(
                owner=owner,
                lane=KIMI_API_MODEL_REQUEST_LANE,
                **admission_options,
            ) as admission:
                response = asyncio.run(bounded_request(_post_kimi_request(
                    f"{base_url.rstrip('/')}/chat/completions",
                    headers={
                        "Authorization": f"Bearer {api_key}",
                        "Content-Type": "application/json",
                        "User-Agent": "BizHub-Business-Agent/1.0",
                    },
                    json=payload,
                    timeout=httpx.Timeout(
                        connect=10.0,
                        read=float(timeout_seconds),
                        write=KIMI_WRITE_TIMEOUT_SECONDS,
                        pool=30.0,
                    ),
                ), max(0.0, deadline - time.monotonic())))
            if response.status_code >= 400:
                category, retryable = classify_kimi_failure(
                    response.text,
                    status_code=response.status_code,
                )
                raise CliproxyAgentError(
                    f"Kimi HTTP {response.status_code}: "
                    f"{response.text[:1000]}",
                    category=category,
                    retryable=retryable,
                    status_code=response.status_code,
                )
            try:
                payload_out = response.json()
                message = payload_out["choices"][0]["message"]
                content = message["content"]
            except (
                json.JSONDecodeError,
                KeyError,
                IndexError,
                TypeError,
            ) as exc:
                raise CliproxyAgentError(
                    "Kimi response missing choices[0].message.content",
                    category="model_response_error",
                ) from exc
            if not isinstance(content, str) or not content.strip():
                raise CliproxyAgentError(
                    "Kimi response content is empty",
                    category="model_response_error",
                )
            usage = payload_out.get("usage")
            logger.info(
                "kimi_call %s",
                json.dumps(
                    {
                        "agent_id": normalized_metadata.get("agent_id"),
                        "request_id": normalized_metadata.get("request_id"),
                        "purpose": purpose,
                        "model": model,
                        "attempt": attempt,
                        "status": "completed",
                        "latency_seconds": round(
                            time.monotonic() - started_at,
                            3,
                        ),
                        "queue_wait_seconds": round(
                            admission.wait_seconds,
                            3,
                        ),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
            _record_direct_call(metadata, model, attempt=attempt, ok=True,
                                usage=usage if isinstance(usage, dict) else None,
                                elapsed_seconds=time.monotonic() - started_at)
            return CliproxyAgentResponse(
                text=content.strip(),
                usage=dict(usage) if isinstance(usage, dict) else {},
                raw_response=payload_out,
            )
        except (httpx.TransportError, CliproxyAgentError, ExecutionBudgetError, TimeoutError, InterruptedError) as exc:
            if isinstance(exc, (ExecutionBudgetError, InterruptedError)):
                error = CliproxyAgentError(str(exc), category="execution_budget", retryable=False)
            elif isinstance(exc, TimeoutError):
                error = CliproxyAgentError("Kimi total request deadline exhausted", category="model_transport", retryable=False)
            elif isinstance(exc, CliproxyAgentError):
                error = exc
            else:
                error = CliproxyAgentError(
                    f"Kimi transport error: {exc}",
                    category="model_transport",
                    retryable=True,
                )
            error.attempts_used = attempt
            logger.warning(
                "kimi_call %s",
                json.dumps(
                    {
                        "agent_id": normalized_metadata.get("agent_id"),
                        "request_id": normalized_metadata.get("request_id"),
                        "purpose": purpose,
                        "model": model,
                        "attempt": attempt,
                        "status": "failed",
                        "category": error.category,
                        "message": str(error)[:120],
                        "latency_seconds": round(
                            time.monotonic() - started_at,
                            3,
                        ),
                    },
                    ensure_ascii=False,
                    sort_keys=True,
                ),
            )
            _record_direct_call(metadata, model, attempt=attempt, ok=False, usage=None,
                                elapsed_seconds=time.monotonic() - started_at)
            if (
                attempt >= attempts
                or time.monotonic() >= deadline
                or not should_retry_cliproxy_immediately(error)
            ):
                raise error
    raise CliproxyAgentError(
        "Kimi transport retry loop ended unexpectedly",
        category="model_transport",
        retryable=True,
    )
