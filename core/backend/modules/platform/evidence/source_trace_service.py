"""Resolve row-level source trace metadata for business pages."""

from collections.abc import Iterable
import re
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from backend.schemas.source_trace import SourceTraceOut


def _message_store() -> Any:
    """消息口：来源模块依赖本模块，不能反过来直接引用，经来源模块登记的组合能力取（和读单平台层同一种借法）。"""
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.source_ingress.composition", "message_store")


def _coerce_int(value: Any) -> int | None:
    if value is None or value == "":
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _source_label(message: Any, fallback_group: str | None, source_kind: str | None) -> str:
    if message is not None:
        group = message.group_name or fallback_group or "微信群"
        if message.wechat_timestamp:
            return f"{group} · {message.wechat_timestamp:%Y-%m-%d %H:%M} · 消息 #{message.id}"
        return f"{group} · 消息 #{message.id}"
    if source_kind == "excel_legacy":
        return "历史 Excel"
    if source_kind and source_kind.startswith("manual"):
        return "人工补录"
    if fallback_group:
        return fallback_group
    return "未标注来源"


def _source_type(message: Any, source_kind: str | None) -> str:
    if message is not None:
        return "wechat_image" if message.msg_type == "image" else "wechat_message"
    if source_kind == "excel_legacy":
        return "excel"
    if source_kind and source_kind.startswith("manual"):
        return "manual"
    return source_kind or "unknown"


_LOCAL_MESSAGE_ID_RE = re.compile(r"(?:^|[?&:|,;\s；])(msg|message_id|wechat_message_id|image_id|source_image_id)=(\d+)")
_SERVER_MESSAGE_ID_RE = re.compile(r"(?:MsgID=|decrypt:|import_growth_result:)(\d+)")


def _looks_like_local_message_id(value: int) -> bool:
    return 0 < value < 2_000_000_000


def _candidate_local_message_ids(*texts: str | None) -> list[int]:
    values: list[int] = []
    for text in texts:
        if not text:
            continue
        for match in _LOCAL_MESSAGE_ID_RE.finditer(text):
            value = _coerce_int(match.group(2))
            if value is not None and _looks_like_local_message_id(value):
                values.append(value)
    return list(dict.fromkeys(values))


def _candidate_source_message_ids(source_message_id: str | None, note: str | None) -> list[str]:
    candidates: list[str] = []
    for text in (source_message_id, note):
        if not text:
            continue
        stripped = text.strip()
        if stripped:
            candidates.append(stripped)
        for token in _SERVER_MESSAGE_ID_RE.findall(text):
            candidates.extend([token, f"decrypt:{token}", f"import_growth_result:{token}"])
        if stripped.startswith("manual_image:"):
            tail = stripped.rsplit(":", 1)[-1].strip()
            if tail.isdigit():
                candidates.extend([tail, f"decrypt:{tail}", f"import_growth_result:{tail}"])
    return list(dict.fromkeys(candidates))


class SourceTraceResolver:
    """Small per-request cache for WeChat message source metadata."""

    def __init__(self, db: AsyncSession):
        self.db = db
        self._messages: dict[int, Any] = {}
        self._source_messages: dict[str, Any] = {}

    async def _load_messages(self, ids: Iterable[int]) -> None:
        missing = [value for value in dict.fromkeys(ids) if value not in self._messages]
        if not missing:
            return
        found = await _message_store().get_messages(missing)
        for message_id in missing:
            self._messages[message_id] = found.get(message_id)

    async def _load_messages_by_source_ids(self, source_ids: Iterable[str]) -> None:
        missing = [value for value in dict.fromkeys(source_ids) if value and value not in self._source_messages]
        if not missing:
            return
        rows = await _message_store().list_messages(source_message_ids=missing)
        found = {row.source_message_id: row for row in rows if row.source_message_id}
        for source_id in missing:
            self._source_messages[source_id] = found.get(source_id)

    async def preload(
        self,
        *,
        message_ids: Iterable[Any] = (),
        source_message_ids: Iterable[str | None] = (),
        notes: Iterable[str | None] = (),
    ) -> None:
        """Warm one request cache in bounded batches before resolving many rows."""

        source_values = [value for value in source_message_ids if value]
        note_values = [value for value in notes if value]
        local_ids = [
            value
            for raw in message_ids
            if (value := _coerce_int(raw)) is not None
        ]
        local_ids.extend(_candidate_local_message_ids(*source_values, *note_values))
        source_ids: list[str] = []
        for value in source_values:
            source_ids.extend(_candidate_source_message_ids(value, None))
        for value in note_values:
            source_ids.extend(_candidate_source_message_ids(None, value))
        await self._load_messages(local_ids)
        await self._load_messages_by_source_ids(source_ids)

    async def resolve(
        self,
        *,
        source_wechat_message_id: Any = None,
        source_image_id: Any = None,
        context_message_id: Any = None,
        source_message_id: str | None = None,
        source_group_name: str | None = None,
        source_kind: str | None = None,
        note: str | None = None,
    ) -> SourceTraceOut | None:
        # Row-level manual supplements can carry a more precise image id in notes.
        # Keep that ahead of the batch/message source so multi-image batches do not
        # open an unrelated first photo.
        note_image_ids = _candidate_local_message_ids(note)
        candidate_ids = [
            _coerce_int(source_image_id),
            *note_image_ids,
            _coerce_int(source_wechat_message_id),
            _coerce_int(context_message_id),
        ]
        candidate_ids.extend(_candidate_local_message_ids(source_message_id))
        ids = [value for value in candidate_ids if value is not None]
        if ids:
            await self._load_messages(ids)

        source_ids = _candidate_source_message_ids(source_message_id, note)
        if source_ids:
            await self._load_messages_by_source_ids(source_ids)

        messages = [self._messages.get(value) for value in ids if value is not None]
        messages.extend(self._source_messages.get(value) for value in source_ids)
        primary_message = next((msg for msg in messages if msg is not None), None)
        image_message = next((msg for msg in messages if msg is not None and msg.msg_type == "image"), None)

        if primary_message is None and not any([source_message_id, source_group_name, source_kind, note]):
            return None

        primary_id = primary_message.id if primary_message else _coerce_int(source_wechat_message_id)
        image_id = image_message.id if image_message else None
        return SourceTraceOut(
            source_type=_source_type(primary_message, source_kind),
            source_label=_source_label(primary_message, source_group_name, source_kind),
            wechat_message_id=primary_id,
            image_message_id=image_id,
            has_image=image_id is not None,
            image_url=f"/api/wechat/messages/{image_id}/image" if image_id is not None else None,
            workbench_url=f"/messages/review?message_id={primary_id}" if primary_id is not None else None,
            source_message_id=(primary_message.source_message_id if primary_message else source_message_id),
            group_name=(primary_message.group_name if primary_message else source_group_name),
            sender=(primary_message.sender if primary_message else None),
            wechat_timestamp=(primary_message.wechat_timestamp if primary_message else None),
            note=note,
        )


async def attach_source_trace(
    db: AsyncSession,
    rows: list[dict[str, Any]],
    *,
    get_source: Any,
) -> list[dict[str, Any]]:
    resolver = SourceTraceResolver(db)
    for row in rows:
        source_kwargs = get_source(row) or {}
        trace = await resolver.resolve(**source_kwargs)
        if trace is not None:
            row["source_trace"] = trace.model_dump(mode="python")
    return rows
