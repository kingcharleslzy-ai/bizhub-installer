"""智能助手页“谁正在干什么”：每位助手手上正在跑的那一件（一句人话、第几步、几点开工）。

网页、后台读单是不同进程，正在跑的状态各在各的内存里，所以开工、换步、收工各记一笔到
``data/agent-team/activity.json``（和主备调度同一把文件锁、原子替换）。一件活一次开工、两三次换步、
一次收工，量很小。进程崩了没来得及收工的，最后一次更新 15 分钟后自动不算。
记不进去只写一行日志，不影响助手干活。
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
import logging
import time
from typing import Any, AsyncIterator
import uuid
from zoneinfo import ZoneInfo

from backend.config import settings

from . import agent_model_routing as routing

logger = logging.getLogger(__name__)

ACTIVITY_FILE = "activity.json"
STALE_SECONDS = 15 * 60


def _now_text() -> str:
    return datetime.now(ZoneInfo(settings.business_timezone)).isoformat(timespec="seconds")


def _change(token: str, update: dict[str, Any] | None) -> None:
    try:
        with routing._locked() as directory:
            data = routing._read_json(directory / ACTIVITY_FILE, {})
            runs = data.get("runs") if isinstance(data.get("runs"), dict) else {}
            cutoff = time.time() - STALE_SECONDS
            runs = {key: value for key, value in runs.items()
                    if isinstance(value, dict) and float(value.get("touched") or 0) >= cutoff}
            if update is None:
                runs.pop(token, None)
            elif token in runs or "agent_id" in update:
                runs[token] = {**runs.get(token, {}), **update, "touched": time.time()}
            routing._write_json(directory / ACTIVITY_FILE, {"version": 1, "runs": runs})
    except Exception:  # noqa: BLE001
        logger.warning("agent activity not recorded token=%s", token, exc_info=True)


class Activity:
    """一件正在干的活；``step(i)`` 换到第 i 步（从 0 数），只往前走。"""

    def __init__(self, token: str) -> None:
        self.token = token
        self.current = 0

    def step(self, index: int) -> None:
        if index > self.current:
            self.current = index
            _change(self.token, {"step": index})


@asynccontextmanager
async def working(agent_id: str, text: str, steps: tuple[str, ...] | list[str]) -> AsyncIterator[Activity]:
    """包住一件活：进门记开工，出门（不论成败）记收工。"""

    import asyncio

    token = uuid.uuid4().hex
    await asyncio.to_thread(_change, token, {"agent_id": agent_id, "text": text, "steps": list(steps), "step": 0,
                                             "started_at": _now_text()})
    try:
        yield Activity(token)
    finally:
        await asyncio.to_thread(_change, token, None)


def current() -> dict[str, dict[str, Any]]:
    """每位助手最新开工的那一件；没在干的不列。"""

    data = routing._read_json(routing.store_dir() / ACTIVITY_FILE, {})
    runs = data.get("runs") if isinstance(data.get("runs"), dict) else {}
    cutoff = time.time() - STALE_SECONDS
    latest: dict[str, dict[str, Any]] = {}
    for value in runs.values():
        if not isinstance(value, dict) or float(value.get("touched") or 0) < cutoff:
            continue
        agent_id = str(value.get("agent_id") or "")
        if not agent_id:
            continue
        if agent_id not in latest or str(value.get("started_at") or "") > str(latest[agent_id].get("started_at") or ""):
            latest[agent_id] = value
    return {agent_id: {"busy": True, "text": str(value.get("text") or "正在干活"),
                       "step": int(value.get("step") or 0), "steps": list(value.get("steps") or []),
                       "started_at": value.get("started_at")}
            for agent_id, value in latest.items()}
