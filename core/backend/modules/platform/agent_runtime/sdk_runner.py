"""Official SDK execution with the existing request admission and task deadline.

Callers supply tools and immutable input; this module owns no business writer.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Awaitable, Callable
from contextlib import asynccontextmanager
from dataclasses import dataclass
import json
import math
import time
from typing import TYPE_CHECKING, Any

from .execution import bounded_request, current_execution_budget


if TYPE_CHECKING:
    from openai import AsyncOpenAI


_PARENT_BUDGET_COMPLETION_RESERVE_SECONDS = 5.0
_PARENT_BUDGET_COMPLETION_RESERVE_RATIO = 0.05


@dataclass(frozen=True)
class SdkModelBinding:
    model: Any
    owned_client: Any
    model_name: str
    model_settings: dict[str, Any]
    model_api: str = "responses"


class AgentsToolLoopError(RuntimeError):
    def __init__(self, message: str, *, category: str, retryable: bool = False,
                 model_call_count: int = 0) -> None:
        super().__init__(message)
        self.category = category
        self.retryable = retryable
        self.model_call_count = model_call_count


@dataclass(frozen=True)
class AgentsToolLoopResult:
    result: ToolRun
    model_name: str
    elapsed_seconds: float


async def finish_sdk_cleanup(
    task: asyncio.Future[Any], *, propagate_cancellation: bool = False,
) -> Any:
    """Join owned cleanup without forwarding a second consumer cancellation."""
    cancelled = False
    while not task.done():
        try:
            await asyncio.shield(task)
        except asyncio.CancelledError:
            cancelled = True
    result = task.result()
    if cancelled and propagate_cancellation:
        raise asyncio.CancelledError
    return result


async def close_sdk_client(client: Any) -> None:
    if client is not None:
        await finish_sdk_cleanup(asyncio.ensure_future(client.close()),
                                 propagate_cancellation=True)


@dataclass(frozen=True)
class FunctionTool:
    name: str
    description: str
    params_json_schema: dict[str, Any]
    on_invoke_tool: Callable[[Any, str], Awaitable[Any]]

    def definition(self) -> dict[str, Any]:
        return {"name": self.name, "description": self.description,
                "parameters": self.params_json_schema, "strict": False}


@dataclass(frozen=True)
class ModelTurn:
    output: list[dict[str, Any]]
    usage: Any


@dataclass(frozen=True)
class ToolRun:
    raw_responses: list[ModelTurn]
    final_output: Any


class ModelBehaviorError(ValueError):
    """The provider returned a refusal, invalid tool call or failed terminal event."""

    def __init__(self, message: str, *, usage: Any = None) -> None:
        super().__init__(message)
        self.usage = usage


def stream_failure_detail(exc: BaseException) -> str:
    # The SDK may expose request_timeout only as APIError.code, not in str(exc).
    return f'{json.dumps({"code": getattr(exc, "code", None)})} {exc}'


def transient_stream_failure(exc: Exception) -> bool:
    from .cliproxy_agent_client import classify_cliproxy_failure

    return classify_cliproxy_failure(stream_failure_detail(exc))[1]


@asynccontextmanager
async def _joined_stream(stream: Any) -> AsyncIterator[Any]:
    iterator = aiter(stream)
    try:
        yield iterator
    finally:
        async def close_stream() -> None:
            try:
                if hasattr(iterator, "aclose"):
                    await iterator.aclose()
            finally:
                await stream.close()

        await finish_sdk_cleanup(asyncio.create_task(close_stream()), propagate_cancellation=True)


def _chat_messages(instructions: str, items: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Project the common Responses history onto Chat, keeping parallel calls together."""
    messages: list[dict[str, Any]] = [{"role": "system", "content": instructions}]
    for item in items:
        kind = item.get("type")
        if kind == "function_call":
            if messages[-1]["role"] != "assistant":
                messages.append({"role": "assistant", "content": None})
            messages[-1].setdefault("tool_calls", []).append({
                "type": "function", "id": item["call_id"],
                "function": {"name": item["name"], "arguments": item["arguments"]},
            })
        elif kind == "function_call_output":
            result = item["output"]
            if isinstance(result, list):
                result = "".join(part["text"] for part in result if part["type"] == "input_text")
            messages.append({"role": "tool", "tool_call_id": item["call_id"], "content": result})
        elif "role" in item:
            content = item["content"]
            if isinstance(content, list):
                content = [
                    {"type": "image_url", "image_url": {"url": p["image_url"], "detail": p.get("detail", "auto")}}
                    if p["type"] == "input_image" else {"type": "text", "text": p["text"]}
                    for p in content if p["type"] in {"input_image", "input_text", "output_text"}
                ]
            message = {"role": item["role"], "content": content}
            if "reasoning_content" in item:
                message["reasoning_content"] = item["reasoning_content"]
            messages.append(message)
    return messages


async def _chat_turn(stream: Any) -> ModelTurn:
    # The high-level .stream() parser requires strict tools. Accumulate non-strict
    # reader schemas with the SDK's chunk state instead, including the usage trailer.
    from openai.lib.streaming.chat import ChatCompletionStreamState
    from openai.types.chat.chat_completion_chunk import ChoiceDeltaToolCallFunction
    from httpx import RemoteProtocolError

    state = ChatCompletionStreamState()
    finished = False
    async with _joined_stream(stream) as chunks:
        async for chunk in chunks:
            # A provider can send just the id/index first. The SDK concatenates
            # deltas by index but expects a function object on every fragment.
            for choice in chunk.choices:
                for delta in choice.delta.tool_calls or ():
                    if delta.function is None:
                        delta.function = ChoiceDeltaToolCallFunction(name="", arguments="")
            state.handle_chunk(chunk)
            if chunk.choices and chunk.choices[0].finish_reason:
                finished = True
    if not finished:
        raise RemoteProtocolError("stream disconnected before completion")
    completion = state.current_completion_snapshot
    choice = completion.choices[0]
    message = choice.message
    if choice.finish_reason not in {"stop", "tool_calls"} or message.refusal:
        raise ModelBehaviorError(f"Chat refused or incomplete: {choice.finish_reason}", usage=completion.usage)
    output = []
    if message.content or getattr(message, "reasoning_content", None):
        assistant = {"role": "assistant", "content": message.content or ""}
        if getattr(message, "reasoning_content", None):
            assistant["reasoning_content"] = message.reasoning_content
        output.append(assistant)
    for call in message.tool_calls or ():
        output.append({"type": "function_call", "name": call.function.name,
                       "arguments": call.function.arguments, "call_id": call.id})
    return ModelTurn(output, completion.usage)


@dataclass(frozen=True)
class JoinedResponsesModel:
    model: str
    openai_client: AsyncOpenAI
    model_api: str

    async def get_response(self, *, system_instructions: str, input: list[dict[str, Any]],
                           model_settings: dict[str, Any], tools: list[FunctionTool],
                           parallel_tool_calls: bool, on_event: Callable[[Any], None]) -> ModelTurn:
        from httpx import RemoteProtocolError

        settings = dict(model_settings)
        if self.model_api == "chat_completions":
            stream = await self.openai_client.chat.completions.create(
                model=self.model, messages=_chat_messages(system_instructions, input),
                tools=[{"type": "function", "function": tool.definition()} for tool in tools],
                stream=True, stream_options={"include_usage": True}, parallel_tool_calls=parallel_tool_calls, **settings,
            )
            return await _chat_turn(stream)

        if "reasoning_effort" in settings:
            settings["reasoning"] = {"effort": settings.pop("reasoning_effort")}
        # Chat reasoning_content belongs only to that wire format, never Responses.
        history = [item if "reasoning_content" not in item else
                   {"role": item["role"], "content": item["content"]} for item in input]
        stream = await self.openai_client.responses.create(
            model=self.model, instructions=system_instructions, input=history, stream=True,
            tools=[{"type": "function", **tool.definition()} for tool in tools],
            parallel_tool_calls=parallel_tool_calls, **settings,
        )
        response = None
        completed_items = {}
        async with _joined_stream(stream) as events:
            async for event in events:
                on_event(event)
                if event.type == "response.output_item.done":
                    completed_items[event.output_index] = event.item
                elif event.type == "response.completed":
                    response = event.response
                    break
                elif event.type in {"error", "response.error", "response.failed", "response.incomplete"}:
                    failed = getattr(event, "response", None)
                    error = getattr(failed, "error", None) or event
                    raise ModelBehaviorError(json.dumps({
                        "type": event.type, "code": getattr(error, "code", None),
                        "message": getattr(error, "message", None),
                        "reason": getattr(getattr(failed, "incomplete_details", None), "reason", None),
                    }), usage=getattr(failed, "usage", None))
        if response is None:
            raise RemoteProtocolError("stream closed before response.completed")
        # Some gateways leave the terminal output empty after streaming all items.
        output = response.output or [completed_items[i] for i in sorted(completed_items)]
        if any(part.type == "refusal" for item in output if item.type == "message" for part in item.content):
            raise ModelBehaviorError("Responses refusal", usage=response.usage)
        return ModelTurn([item.model_dump(exclude_none=True) for item in output], response.usage)


def _deadline_before_parent_budget(
    requested_seconds: float,
    *,
    parent_budget: Any,
) -> float:
    """Leave time to persist a typed SDK timeout before the parent expires."""

    remaining = parent_budget.remaining()
    if requested_seconds < remaining:
        return requested_seconds
    reserve = min(
        _PARENT_BUDGET_COMPLETION_RESERVE_SECONDS,
        remaining * _PARENT_BUDGET_COMPLETION_RESERVE_RATIO,
    )
    return max(0.001, remaining - reserve)


class CountingAgentsModel:
    def __init__(self, delegate: Any) -> None:
        self._delegate = delegate
        self.started_model_call_count = 0

    async def get_response(self, **kwargs: Any) -> Any:
        self.started_model_call_count += 1
        return await self._delegate.get_response(**kwargs)


def sdk_usage_payload(usage: Any) -> dict[str, int]:
    details = getattr(usage, "input_tokens_details", None) or getattr(usage, "prompt_tokens_details", None)
    return {
        "input_tokens": int(getattr(usage, "input_tokens", None) or getattr(usage, "prompt_tokens", 0) or 0),
        "output_tokens": int(getattr(usage, "output_tokens", None) or getattr(usage, "completion_tokens", 0) or 0),
        "cached_tokens": int(getattr(details, "cached_tokens", 0) or 0),
    }


async def run_agents_tool_loop(
    *, name: str, instructions: str, input: Any, tools: list[Any], context: Any,
    tool_use_behavior: Any, model_binding: SdkModelBinding, max_turns: int,
    deadline_seconds: float, request_owner: str, workflow_name: str,
    error_prefix: str = "business_agents_sdk",
    model_api: str = "responses", extra_body: dict[str, Any] | None = None,
    require_tool_completion: bool = False,
    call_model_input_filter: Any = None,
    # 一步里同时执行几个函数工具；默认 1（照旧串行）。大于 1 且走 responses 时让模型一步发多个调用。
    max_tool_concurrency: int = 1,
) -> AgentsToolLoopResult:
    """Run tools only after the admitted HTTP attempt has closed and released its slot."""
    client = model_binding.owned_client
    try:
        if (isinstance(max_turns, bool) or not isinstance(max_turns, int) or max_turns < 1
            or isinstance(deadline_seconds, bool)
            or not isinstance(deadline_seconds, (int, float))
            or not math.isfinite(deadline_seconds) or deadline_seconds <= 0):
            raise AgentsToolLoopError(f"{error_prefix}_budget_not_configured",
                                      category="runtime_configuration")
        budget = current_execution_budget()
        if budget is not None:
            budget.check()
            deadline_seconds = _deadline_before_parent_budget(
                deadline_seconds,
                parent_budget=budget,
            )
        if model_api not in {"responses", "chat_completions"}:
            raise AgentsToolLoopError("unsupported_sdk_model_api", category="runtime_configuration")
        model = model_binding.model
        by_name = {tool.name: tool for tool in tools}
        limit = asyncio.Semaphore(max(1, int(max_tool_concurrency)))

        async def invoke(call: dict[str, Any]) -> dict[str, Any]:
            async with limit:
                if budget is not None:
                    budget.check()
                result = await by_name[call["name"]].on_invoke_tool(context, call["arguments"])
                return {"type": "function_call_output", "call_id": call["call_id"], "output": result}

        async def run() -> ToolRun:
            history = list(input) if not isinstance(input, str) else [{"role": "user", "content": input}]
            responses = []
            for _ in range(max_turns):
                if budget is not None:
                    budget.check()
                if call_model_input_filter:
                    history = call_model_input_filter(history)
                response = await model.get_response(
                    system_instructions=instructions, input=history, tools=tools,
                    model_settings=model_binding.model_settings, parallel_tool_calls=max_tool_concurrency > 1,
                )
                responses.append(response)
                items = [item if isinstance(item, dict) else item.model_dump(exclude_none=True)
                         for item in response.output]
                calls = [item for item in items if item.get("type") == "function_call"]
                if not calls:
                    if require_tool_completion:
                        raise ModelBehaviorError("required function call missing")
                    return ToolRun(responses, None)
                for call in calls:
                    if (call.get("name") not in by_name or not call.get("call_id")
                            or call.get("status", "completed") != "completed"):
                        raise ModelBehaviorError("unknown or incomplete function call")
                    try:
                        args = json.loads(call.get("arguments"))
                    except (TypeError, ValueError) as exc:
                        raise ModelBehaviorError("invalid function arguments") from exc
                    if not isinstance(args, dict):
                        raise ModelBehaviorError("function arguments must be an object")
                # Do not leak a sibling tool into the next batch on error or cancellation.
                tasks = [asyncio.create_task(invoke(call)) for call in calls]
                group = asyncio.gather(*tasks)
                try:
                    outputs = await asyncio.shield(group)
                finally:
                    for task in tasks:
                        if not task.done() and not task.cancelling():
                            task.cancel()
                    await finish_sdk_cleanup(asyncio.gather(group, *tasks, return_exceptions=True),
                                             propagate_cancellation=True)
                final = await tool_use_behavior(context, outputs)
                if final is not None:
                    return ToolRun(responses, final)
                history = [*history, *items, *outputs]
            raise AgentsToolLoopError(
                f"{error_prefix}_turn_budget_exhausted", category="sdk_turn_budget_exhausted",
                model_call_count=model.started_model_call_count,
            )

        started = time.perf_counter()
        try:
            result = await bounded_request(run(), deadline_seconds)
        except AgentsToolLoopError:
            raise
        except TimeoutError as exc:
            raise AgentsToolLoopError(
                # 整次跑满时限是这一次读不完，不是模型或网络断了（断网另有 model_transport）。
                f"{error_prefix}_deadline_exceeded", category="execution_budget", retryable=True,
                model_call_count=model.started_model_call_count,
            ) from exc
        except Exception as exc:
            import httpx
            from openai import APIConnectionError, APIError, APIStatusError, AuthenticationError, PermissionDeniedError

            if isinstance(exc, (PermissionError, AuthenticationError, PermissionDeniedError)):
                category, retryable = "model_auth_unavailable", False
            elif isinstance(exc, ModelBehaviorError):
                retryable = transient_stream_failure(exc)
                category = "model_transport" if retryable else "model_contract"
            elif isinstance(exc, APIConnectionError):
                category, retryable = "model_transport", True
            elif isinstance(exc, APIStatusError):
                retryable = exc.status_code in {408, 429} or exc.status_code >= 500
                category = "model_transport" if retryable else "runtime_configuration"
            elif isinstance(exc, httpx.TransportError):
                # e.g. RemoteProtocolError "peer closed connection" mid-stream.
                category, retryable = "model_transport", True
            elif isinstance(exc, APIError) and transient_stream_failure(exc):
                # Stream error events such as "servers are currently overloaded".
                category, retryable = "model_transport", True
            else:
                category = str(getattr(exc, "category", "") or "runtime_execution")
                retryable = bool(getattr(exc, "retryable", False))
            raise AgentsToolLoopError(
                f"{error_prefix}_execution_failed:{type(exc).__name__}:{exc}",
                category=category, retryable=retryable,
                model_call_count=model.started_model_call_count,
            ) from exc
        return AgentsToolLoopResult(result, model_binding.model_name, time.perf_counter() - started)
    finally:
        await close_sdk_client(client)
