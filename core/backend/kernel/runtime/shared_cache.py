"""进程之间共用的缓存（不是业务事实）：状态目录下一个键一个 JSON 文件，整份原子覆盖，读不到当没有。

后台进程算、网页进程和运维脚本读的那几样（运行快照、总监简报、冷页面快照）放这里，不进数据库：
重启或文件丢了就等下一轮重算。和开关、告警去重的状态文件同一种放法（写临时文件再改名）。
"""

from __future__ import annotations

import json
import os
import re
import uuid
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

_SAFE_KEY = re.compile(r"[^A-Za-z0-9_.-]+")


def shared_cache_root() -> Path:
    from backend.config import settings

    return Path(settings.runtime_cache_root).expanduser()


def _path(key: str) -> Path:
    name = _SAFE_KEY.sub("_", str(key or "").strip()) or "_"
    return shared_cache_root() / f"{name[:160]}.json"


def shared_cache_revision(key: str) -> tuple[int, int] | None:
    """Identify an atomically published snapshot without decoding its contents."""
    try:
        stat = _path(key).stat()
    except FileNotFoundError:
        return None
    return stat.st_ino, stat.st_mtime_ns


def write_shared_cache(key: str, payload: Any) -> str:
    """整份覆盖写一个键，返回写入时刻（UTC，秒）。"""

    path = _path(key)
    path.parent.mkdir(parents=True, exist_ok=True)
    written_at = datetime.now(UTC).isoformat(timespec="seconds")
    tmp_path = path.with_name(f".{path.name}.{uuid.uuid4().hex}.tmp")
    tmp_path.write_text(json.dumps({"written_at": written_at, "payload": payload}, ensure_ascii=False, default=str),
                        encoding="utf-8")
    os.chmod(tmp_path, 0o600)
    tmp_path.replace(path)
    return written_at


def read_shared_cache(key: str) -> tuple[Any, datetime] | None:
    """读一个键：``(内容, 写入时刻 UTC)``；没有、读坏了都返回 None。"""

    try:
        envelope = json.loads(_path(key).read_text(encoding="utf-8"))
        written_at = datetime.fromisoformat(str(envelope["written_at"]))
    except (OSError, ValueError, KeyError, TypeError):
        return None
    if written_at.tzinfo is None:
        written_at = written_at.replace(tzinfo=UTC)
    return envelope.get("payload"), written_at


class SnapshotPreparing(RuntimeError):
    """后台算的冷快照还没出来：网页进程不当场算（一次几十秒，会把网页堵住），统一回“××正在算，算好自动换上”
    （网页入口把它回成 HTTP 202、正文不带数据），页面下一轮再取，后台算好自然换上。"""

    def __init__(self, label: str) -> None:
        self.label = str(label or "这一块")
        super().__init__(f"{self.label}正在算，算好自动换上")


def drop_shared_cache(key_prefix: str, *, keep: int = 0) -> int:
    """删掉以这个前缀开头的键，按写入先后留最近 ``keep`` 个；返回删了几个。"""

    root = shared_cache_root()
    prefix = _SAFE_KEY.sub("_", key_prefix)
    try:
        paths = sorted((path for path in root.glob(f"{prefix}*.json")), key=lambda path: path.stat().st_mtime,
                       reverse=True)
    except OSError:
        return 0
    removed = 0
    for path in paths[keep:]:
        try:
            path.unlink()
            removed += 1
        except OSError:
            continue
    return removed


__all__ = ["SnapshotPreparing", "drop_shared_cache", "read_shared_cache", "shared_cache_root", "write_shared_cache"]
