"""Cross-process admission control for model requests and legacy jobs."""

from __future__ import annotations

import asyncio
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass
from datetime import datetime, timezone
import fcntl
import json
import logging
import os
from pathlib import Path
import time
from threading import Event
from typing import Any, AsyncIterator, Iterator, TextIO
from uuid import uuid4

from backend.config import settings
from .business_text_catalog import semantic_agent_names_by_kind


logger = logging.getLogger(__name__)


def _business_agent_model_request_rotation() -> tuple[str, ...]:
    return (
        "growth-image-agent",
        "processing-chain-agent",
        "trade-ledger-agent",
        # Enabled mail-channel agents join the rotation last; their names are
        # declared by the owning modules' registry business_text labels.
        *sorted(semantic_agent_names_by_kind("mail")),
    )

CLIPROXY_AUTH_POOL_SCHEMA_VERSION = "cliproxy.auth_pool_status.v2"
CLIPROXY_AUTH_POOL_MAX_AGE_SECONDS = 2 * 60 * 60
CODEX_AUTH_MODEL_REQUEST_LANE = "codex-auth"
KIMI_API_MODEL_REQUEST_LANE = "kimi-api"


@dataclass(frozen=True)
class ModelRequestAdmission:
    lane: str
    owner: str
    ticket: str
    wait_seconds: float
    lock_path: str
    queue_depth_at_entry: int
    capacity: int
    slot_index: int


def _try_lock(handle: TextIO) -> bool:
    try:
        fcntl.flock(handle.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
    except BlockingIOError:
        return False
    return True


def _unlock(handle: TextIO) -> None:
    fcntl.flock(handle.fileno(), fcntl.LOCK_UN)


def _model_request_lane_path(lane: str) -> Path:
    configured = Path(
        settings.business_agent_model_request_lock_path
    ).expanduser()
    if lane == CODEX_AUTH_MODEL_REQUEST_LANE:
        return configured
    return configured.with_name(
        f"{configured.stem}-{lane}{configured.suffix}"
    )


def _model_request_slot_paths(lock_path: Path, *, capacity: int) -> tuple[Path, ...]:
    return tuple(
        lock_path
        if index == 1
        else lock_path.with_name(f"{lock_path.name}.slot-{index:03d}")
        for index in range(1, capacity + 1)
    )


def _parse_snapshot_datetime(value: object) -> datetime | None:
    text = str(value or "").strip()
    if not text:
        return None
    try:
        parsed = datetime.fromisoformat(text.replace("Z", "+00:00"))
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)


def _effective_model_request_capacity(
    *,
    configured_capacity: int | None = None,
    auth_pool_status_path: str | Path | None = None,
    app_mode: str | None = None,
    now: datetime | None = None,
) -> int:
    """Use configured concurrency when a fresh auth-pool snapshot is healthy.

    Credential slots measure authentication availability, not HTTP request
    concurrency. One healthy credential may serve several concurrent requests.
    Development and tests may run without the Tencent runtime snapshot.  Live
    processes fail safe to one request when that snapshot is missing,
    malformed, or stale instead of silently falling back to the configured
    upper bound.  A zero-slot snapshot also keeps one serialized permit so the
    Proxy can return the typed authentication failure through the normal
    technical-backoff path.
    """

    configured = max(
        1,
        min(
            int(
                settings.business_agent_model_request_capacity
                if configured_capacity is None
                else configured_capacity
            ),
            8,
        ),
    )
    mode = str(settings.app_mode if app_mode is None else app_mode).strip().lower()
    raw_path = (
        settings.business_agent_model_request_auth_pool_status_path
        if auth_pool_status_path is None
        else auth_pool_status_path
    )
    path = Path(str(raw_path or "").strip()).expanduser()
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        if mode == "live":
            logger.warning(
                "Model request capacity clamped to one: auth-pool snapshot "
                "unavailable path=%s error_type=%s",
                path,
                type(exc).__name__,
            )
            return 1
        return configured
    current = now or datetime.now(timezone.utc)
    if current.tzinfo is None:
        current = current.replace(tzinfo=timezone.utc)
    generated_at = (
        _parse_snapshot_datetime(payload.get("generated_at"))
        if isinstance(payload, dict)
        else None
    )
    healthy_slots = (
        payload.get("healthy_codex_slot_count")
        if isinstance(payload, dict)
        else None
    )
    valid_count = (
        isinstance(healthy_slots, int)
        and not isinstance(healthy_slots, bool)
        and healthy_slots >= 0
    )
    age_seconds = (
        (current.astimezone(timezone.utc) - generated_at.astimezone(timezone.utc))
        .total_seconds()
        if generated_at is not None
        else None
    )
    fresh = (
        age_seconds is not None
        and -300 <= age_seconds <= CLIPROXY_AUTH_POOL_MAX_AGE_SECONDS
    )
    valid = (
        isinstance(payload, dict)
        and payload.get("schema_version") == CLIPROXY_AUTH_POOL_SCHEMA_VERSION
        and valid_count
        and fresh
    )
    if not valid:
        if mode == "live":
            logger.warning(
                "Model request capacity clamped to one: auth-pool snapshot "
                "invalid_or_stale path=%s",
                path,
            )
            return 1
        return configured
    return configured if healthy_slots > 0 else 1


def _model_request_capacity_for_lane(lane: str) -> int:
    """Return provider-scoped capacity without crossing auth boundaries."""

    if lane == CODEX_AUTH_MODEL_REQUEST_LANE:
        return _effective_model_request_capacity()
    if lane == KIMI_API_MODEL_REQUEST_LANE:
        return max(
            1,
            min(int(settings.business_agent_kimi_request_capacity), 8),
        )
    raise ValueError(f"unsupported model request admission lane: {lane}")


def _pid_is_alive(pid: int) -> bool:
    if pid <= 0:
        return False
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    return True


def _ticket_pid(path: Path) -> int | None:
    parts = path.stem.split("-")
    if len(parts) < 3:
        return None
    try:
        return int(parts[1])
    except ValueError:
        return None


def _ordered_tickets(queue_dir: Path) -> list[Path]:
    tickets: list[Path] = []
    for path in sorted(queue_dir.glob("*.ticket"), key=lambda item: item.name):
        pid = _ticket_pid(path)
        if pid is not None and not _pid_is_alive(pid):
            try:
                path.unlink()
            except FileNotFoundError:
                pass
            continue
        tickets.append(path)
    return tickets


def _ticket_agent(path: Path) -> str:
    try:
        owner = path.read_text(encoding="utf-8").splitlines()[0].strip()
    except (OSError, IndexError):
        return "unknown"
    return owner.partition(":")[0] or "unknown"


def _next_fair_ticket(
    tickets: list[Path],
    *,
    last_agent: str | None,
) -> Path | None:
    """Choose one FIFO ticket from the next Agent in stable round-robin order.

    The four Business Agents keep their place in the rotation even after the
    selected Agent's last queued ticket is removed.  Without that stable ring,
    capacity greater than one can let one Agent's second request jump ahead of
    another waiting Agent whenever ``last_agent`` is absent from the remaining
    queue.  Non-Business-Agent callers retain FIFO order after the formal ring.
    """

    if not tickets:
        return None
    first_by_agent: dict[str, Path] = {}
    agent_order: list[str] = []
    for ticket in tickets:
        agent = _ticket_agent(ticket)
        if agent in first_by_agent:
            continue
        first_by_agent[agent] = ticket
        agent_order.append(agent)
    if len(first_by_agent) == 1:
        return next(iter(first_by_agent.values()))
    rotation = _business_agent_model_request_rotation()
    stable_rotation = [
        *rotation,
        *(
            agent
            for agent in agent_order
            if agent not in rotation
        ),
    ]
    if last_agent in stable_rotation:
        start = stable_rotation.index(str(last_agent)) + 1
        for offset in range(len(stable_rotation)):
            selected_agent = stable_rotation[
                (start + offset) % len(stable_rotation)
            ]
            selected = first_by_agent.get(selected_agent)
            if selected is not None:
                return selected
    return first_by_agent[agent_order[0]]


@contextmanager
def acquire_model_request_slot(
    *,
    owner: str,
    lane: str = CODEX_AUTH_MODEL_REQUEST_LANE,
    poll_seconds: float | None = None,
    deadline: float | None = None,
    cancel_event: Event | None = None,
) -> Iterator[ModelRequestAdmission]:
    """Acquire one fair, process-owned permit for exactly one model attempt.

    Ticket order prevents a multi-call job from immediately reacquiring a
    request slot ahead of another waiting Agent.  A short dispatch lock chooses
    the next fair ticket and one free bounded slot; the slot lock is held only
    for the HTTP attempt and is automatically released on process death.
    """

    lock_path = _model_request_lane_path(lane).resolve()
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    capacity = _model_request_capacity_for_lane(lane)
    slot_paths = _model_request_slot_paths(lock_path, capacity=capacity)
    dispatch_path = lock_path.with_name(f"{lock_path.name}.dispatch")
    queue_dir = lock_path.with_name(f"{lock_path.name}.queue")
    queue_dir.mkdir(parents=True, exist_ok=True)
    fair_state_path = queue_dir / "last-agent.state"
    ticket_name = f"{time.time_ns():020d}-{os.getpid()}-{uuid4().hex}.ticket"
    ticket_path = queue_dir / ticket_name
    ticket_path.write_text(str(owner or "unknown")[:500] + "\n", encoding="utf-8")
    interval = max(
        0.01,
        float(
            poll_seconds
            if poll_seconds is not None
            else settings.group_agent_heavy_lane_poll_seconds
        ),
    )
    started = time.monotonic()
    dispatch_handle = dispatch_path.open("a+", encoding="utf-8")
    slot_handles = [path.open("a+", encoding="utf-8") for path in slot_paths]
    acquired_handle: TextIO | None = None
    acquired_path: Path | None = None
    acquired_slot_index = 0
    queue_depth = 1
    try:
        while acquired_handle is None:
            if cancel_event is not None and cancel_event.is_set():
                raise InterruptedError("model_request_cancelled_while_queued")
            if deadline is not None and time.monotonic() >= deadline:
                raise TimeoutError("model_request_deadline_exceeded_while_queued")
            dispatch_acquired = _try_lock(dispatch_handle)
            if not dispatch_acquired:
                _wait_for_model_slot(interval, deadline=deadline, cancel_event=cancel_event)
                continue
            try:
                tickets = _ordered_tickets(queue_dir)
                queue_depth = max(queue_depth, len(tickets))
                try:
                    last_agent = fair_state_path.read_text(
                        encoding="utf-8"
                    ).strip()
                except OSError:
                    last_agent = ""
                selected = _next_fair_ticket(
                    tickets,
                    last_agent=last_agent or None,
                )
                if selected == ticket_path:
                    for index, (slot_path, slot_handle) in enumerate(
                        zip(slot_paths, slot_handles, strict=True),
                        start=1,
                    ):
                        if not _try_lock(slot_handle):
                            continue
                        acquired_handle = slot_handle
                        acquired_path = slot_path
                        acquired_slot_index = index
                        break
                if acquired_handle is not None:
                    selected_agent = _ticket_agent(ticket_path)
                    try:
                        ticket_path.unlink()
                    except FileNotFoundError:
                        pass
                    fair_state_path.write_text(
                        selected_agent + "\n",
                        encoding="utf-8",
                    )
            finally:
                _unlock(dispatch_handle)
            if acquired_handle is None:
                _wait_for_model_slot(interval, deadline=deadline, cancel_event=cancel_event)
        # Cancellation can race with acquiring a free slot. Never dispatch a
        # request after its host has withdrawn it; the finally block releases it.
        if cancel_event is not None and cancel_event.is_set():
            raise InterruptedError("model_request_cancelled_before_dispatch")
        if deadline is not None and time.monotonic() >= deadline:
            raise TimeoutError("model_request_deadline_exceeded_before_dispatch")
        wait_seconds = max(0.0, time.monotonic() - started)
        acquired_handle.seek(0)
        acquired_handle.truncate()
        acquired_handle.write(f"{owner}\n")
        acquired_handle.flush()
        assert acquired_path is not None
        admission = ModelRequestAdmission(
            lane=lane,
            owner=owner,
            ticket=ticket_name,
            wait_seconds=wait_seconds,
            lock_path=str(acquired_path),
            queue_depth_at_entry=queue_depth,
            capacity=capacity,
            slot_index=acquired_slot_index,
        )
        logger.info(
            "Model request admission acquired lane=%s owner=%s "
            "wait_seconds=%.3f queue_depth=%s capacity=%s slot=%s",
            lane,
            owner,
            wait_seconds,
            queue_depth,
            capacity,
            acquired_slot_index,
        )
        yield admission
    finally:
        if acquired_handle is not None:
            _unlock(acquired_handle)
            logger.info(
                "Model request admission released lane=%s owner=%s "
                "capacity=%s slot=%s",
                lane,
                owner,
                capacity,
                acquired_slot_index,
            )
        for slot_handle in slot_handles:
            slot_handle.close()
        dispatch_handle.close()
        try:
            ticket_path.unlink()
        except FileNotFoundError:
            pass


def _wait_for_model_slot(
    interval: float, *, deadline: float | None, cancel_event: Event | None
) -> None:
    remaining = interval if deadline is None else min(interval, max(0.0, deadline - time.monotonic()))
    if cancel_event is None:
        time.sleep(remaining)
    else:
        cancel_event.wait(remaining)


# Production request admission stays outside the independent SDK/Common package.
from .execution import current_execution_budget
from .sdk_runner import (
    AgentsToolLoopError, CountingAgentsModel, JoinedResponsesModel, SdkModelBinding,
    close_sdk_client, finish_sdk_cleanup,
)


@asynccontextmanager
async def admitted_sdk_model_request(*, deadline: float, owner: str) -> AsyncIterator[None]:
    cancel_event = Event()
    admission = acquire_model_request_slot(
        owner=owner,
        deadline=deadline, cancel_event=cancel_event,
    )
    loop = asyncio.get_running_loop()
    enter_task = loop.run_in_executor(None, admission.__enter__)
    entered = False
    try:
        await asyncio.shield(enter_task)
        entered = True
        budget = current_execution_budget()
        if budget is not None:
            budget.check()
        yield
    except BaseException as exc:
        cancel_event.set()
        if not entered:
            try:
                await finish_sdk_cleanup(enter_task)
                entered = True
            except BaseException:
                entered = False
        if entered:
            exit_task = loop.run_in_executor(
                None, admission.__exit__, type(exc), exc, exc.__traceback__,
            )
            await finish_sdk_cleanup(exit_task)
        raise
    exit_task = loop.run_in_executor(None, admission.__exit__, None, None, None)
    await finish_sdk_cleanup(exit_task, propagate_cancellation=True)


class AdmittedAgentsModel:
    """One fair slot per HTTP attempt, including stream cleanup but never tool work."""

    def __init__(self, delegate: JoinedResponsesModel, *, deadline: float, owner: str) -> None:
        self._delegate = delegate
        self._deadline = deadline
        self._owner = owner
        self._request_index = 0
        self.started_model_call_count = 0

    async def get_response(self, **kwargs: Any) -> Any:
        budget = current_execution_budget()
        if budget is not None:
            budget.check()
        phases: dict[str, int] = {}
        argument_chars: dict[int, int] = {}
        names: dict[int, str] = {}
        allowed_names = {tool.name for tool in kwargs["tools"]}

        def on_event(event: Any) -> None:
            kind = event.type
            if kind in {"response.created", "response.completed", "response.failed",
                        "response.incomplete", "response.output_item.added", "response.output_item.done",
                        "response.function_call_arguments.delta",
                        "response.function_call_arguments.done",
                        "response.reasoning_summary_text.delta", "response.output_text.delta"}:
                phases[kind] = phases.get(kind, 0) + 1
                index = getattr(event, "output_index", None)
                if kind in {"response.output_item.added", "response.output_item.done"}:
                    item = event.item
                    if item.type == "function_call" and item.name in allowed_names:
                        names[index] = item.name
                    if item.type in {"reasoning", "message", "function_call"}:
                        kind = f"{kind}:{item.type}"
                        phases[kind] = phases.get(kind, 0) + 1
                elif kind == "response.function_call_arguments.delta":
                    argument_chars[index] = argument_chars.get(index, 0) + len(event.delta)
                if phases[kind] == 1 or kind.startswith("response.output_item.") or kind == "response.function_call_arguments.done":
                    logger.info("SDK response phase owner=%s request=%s phase=%s elapsed=%.3f tools=%s argument_chars=%s",
                                self._owner, self._request_index, kind, time.monotonic() - started,
                                names, argument_chars)

        self._request_index += 1
        async with admitted_sdk_model_request(
            deadline=self._deadline, owner=f"{self._owner}:request-{self._request_index}",
        ):
            started = time.monotonic()
            self.started_model_call_count += 1
            request = asyncio.create_task(self._delegate.get_response(**kwargs, on_event=on_event))
            try:
                async with asyncio.timeout(max(0.0, self._deadline - started)):
                    return await asyncio.shield(request)
            finally:
                # The SDK closes HTTP inside __anext__ on cancellation. Forward
                # cancellation once only, and join that close before releasing.
                if not request.done():
                    request.cancel()
                    await finish_sdk_cleanup(asyncio.gather(request, return_exceptions=True),
                                             propagate_cancellation=True)
                logger.info("SDK response closed owner=%s request=%s elapsed=%.3f phases=%s tools=%s argument_chars=%s",
                            self._owner, self._request_index, time.monotonic() - started,
                            phases, names, argument_chars)


def production_sdk_client(*, model_config: Any, deadline_seconds: float,
                          error_prefix: str = "business_agents_sdk") -> Any:
    """The same role-scoped official client for direct and tool requests."""
    from openai import AsyncOpenAI
    if not model_config.base_url or not model_config.api_key or not model_config.primary_model:
        raise AgentsToolLoopError(f"{error_prefix}_model_configuration_missing", category="runtime_configuration")
    return AsyncOpenAI(api_key=model_config.api_key, base_url=model_config.base_url,
        max_retries=0, timeout=min(deadline_seconds, model_config.timeout_seconds))


async def production_sdk_model_binding(*, model_config, deadline_seconds, request_owner, injected_model=None,
                                 model_api="responses", extra_body=None, require_tool_completion=False,
                                 error_prefix="business_agents_sdk", session_key=""):
    client = None
    name = type(injected_model).__name__ if injected_model is not None else model_config.primary_model
    # 带了提示词缓存键时加 session_id 请求头。为什么：网关有 2 个上游账号，按 session_id 头粘账号；缓存在账号上，
    # 不带头就在两个账号间来回，同一问后几轮的长说明白发（#3767，12-08 本机对照：带头每次命中 10368/10530，
    # 不带时好时坏、多数只中 2176）。头的值用调用方给的会话键（一段对话一个，网关粘连本就按一段对话设计，
    # Codex CLI 同样做法）；没给才用缓存键本身（那样所有对话粘同一账号）。缓存键仍在请求体里各对话共用。
    cache_key = str((extra_body or {}).get("prompt_cache_key") or "").strip()
    if cache_key and str(session_key or "").strip():
        cache_key = str(session_key).strip()
    settings: dict[str, Any] = {"store": False}
    if model_config.reasoning_effort:
        settings["reasoning_effort"] = model_config.reasoning_effort
    if require_tool_completion:
        settings["tool_choice"] = "required"
    if extra_body:
        settings["extra_body"] = extra_body
    if cache_key:
        settings["extra_headers"] = {"session_id": cache_key}
    try:
        if injected_model is not None:
            model = CountingAgentsModel(injected_model)
        else:
            client = production_sdk_client(model_config=model_config,
                deadline_seconds=deadline_seconds, error_prefix=error_prefix)
            delegate = JoinedResponsesModel(model=name, openai_client=client, model_api=model_api)
            model = AdmittedAgentsModel(delegate, deadline=time.monotonic() + deadline_seconds, owner=request_owner)
        return SdkModelBinding(model, client, name, settings, model_api=model_api)
    except BaseException:
        await close_sdk_client(client)
        raise
