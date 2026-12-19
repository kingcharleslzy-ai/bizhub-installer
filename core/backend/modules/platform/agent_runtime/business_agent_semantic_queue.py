"""Queue and explicit human reprocess helpers for semantic Business Agents."""

from __future__ import annotations

import json
import logging
from collections.abc import Iterable
from typing import Any
from uuid import uuid4

from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import (
    SourceMessage,
    by_message_time,
    load_source_message,
    load_source_messages,
    save_parse_state,
    source_message_store,
)
from .business_agent_semantic_group_runtime import (
    SemanticGroupAgentAdapter,
    build_semantic_group_manifest,
    snapshot_semantic_source_message,
)
from .business_agent_semantic_contract import SEMANTIC_RUNTIME_VERSION
from .business_agent_source_cluster_service import (
    TERMINAL_CLUSTER_STATUSES,
    latest_source_technical_failures,
)
from .source_journal import SOURCE_TECHNICAL_FAILURE_STATUSES
from .business_agent_registry import REVIEW_VERSION, stable_json
from .business_agent_terminal_state_service import (
    reduce_source_terminal_status,
)
from .business_agent_wechat_review_experience import (
    load_wechat_source_terminal_evidence,
)
from .group_agent_runtime_service import (
    build_group_agent_queue_payload,
    load_group_agent_primary_local_path_async,
    parse_group_agent_json_blob,
    queue_group_agent_message,
)
from backend.kernel.runtime.public import repository_root
from .parse_failure_record import ParseAttempt, record_parse_failure
from .source_cluster_store import (
    BLOB_FIELDS,
    SourceClusterMemberRecord,
    SourceClusterRecord,
    get_cluster,
    latest_cluster_for_source,
    list_clusters,
    list_members,
    source_history,
)
from .review_todo_store import WechatReview, get_wechat_review, list_wechat_reviews


logger = logging.getLogger(__name__)


_REQUEUE_PREFLIGHT_VIEW_DIR = (
    repository_root()
    / "scratch"
    / "business-agent-semantic-requeue-preflight"
)
_RECALLED_PARSE_STATUSES = frozenset({"recalled", "recalled_review"})


def _is_recalled_message(message: SourceMessage) -> bool:
    """已撤回消息是不可逆事实（#4210）：任何队列重排或投影恢复入口一律跳过，
    严禁将其重新拉回 agent_pending 或抹除 _source_recall（2026-12-11 20925 反噬事故）。"""
    return (
        str(message.parse_status or "").strip() in _RECALLED_PARSE_STATUSES
        or str(message.parsed_type or "").strip() == "source_recall"
    )


def _review_payload(review: WechatReview) -> dict[str, Any]:
    try:
        value = json.loads(review.suggested_data_json or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _semantic_review_decision_id(
    review: WechatReview,
) -> str | None:
    payload = _review_payload(review)
    if payload.get("schema_version") != REVIEW_VERSION:
        return None
    value = str(payload.get("decision_id") or "").strip()
    return value or None


def _json_object(raw: str | None) -> dict[str, Any]:
    try:
        value = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError):
        return {}
    return value if isinstance(value, dict) else {}


def _wechat_source_id(source_ref: str) -> int | None:
    prefix, separator, raw_id = str(source_ref or "").partition(":")
    if prefix != "wechat" or separator != ":" or not raw_id.isdigit():
        return None
    value = int(raw_id)
    return value if value > 0 else None


def _persisted_manifest_source_refs(
    payload: dict[str, Any],
) -> list[str]:
    sources = payload.get("sources")
    if not isinstance(sources, list):
        return []
    return [
        str(item.get("source_ref") or "")
        for item in sources
        if isinstance(item, dict)
    ]


async def _validated_cluster_members(
    db: AsyncSession,
    *,
    cluster: SourceClusterRecord,
    adapter: SemanticGroupAgentAdapter,
) -> tuple[list[SourceClusterMemberRecord], dict[str, Any]]:
    if cluster.agent_name != adapter.agent_name:
        raise ValueError("source cluster belongs to a different agent")
    expected_count = int(cluster.expected_source_count or 0)
    if expected_count <= 0 or expected_count > 100:
        raise ValueError("source cluster expected source count is invalid")
    members = await list_members(cluster_ids=[int(cluster.id)])
    if len(members) != expected_count:
        raise ValueError("source cluster member set is incomplete")
    if [int(item.ordinal) for item in members] != list(
        range(expected_count)
    ):
        raise ValueError("source cluster member order is incomplete")
    member_refs = [str(item.source_ref) for item in members]
    if len(set(member_refs)) != expected_count:
        raise ValueError("source cluster member refs are not unique")
    for member in members:
        source_id = _wechat_source_id(str(member.source_ref))
        if (
            source_id is None
            or member.source_kind != "wechat"
            or str(member.source_id) != str(source_id)
        ):
            raise ValueError("source cluster contains a non-WeChat member")

    payload = _json_object(cluster.manifest_json)
    if not payload:
        raise ValueError("source cluster manifest is unreadable")
    if (
        str(payload.get("agent_name") or "") != cluster.agent_name
        or str(payload.get("business_date") or "")
        != cluster.business_date
        or str(payload.get("cluster_id") or "") != cluster.cluster_id
        or str(payload.get("scope") or "") != cluster.source_scope
    ):
        raise ValueError("source cluster manifest scope does not match row")
    if str(payload.get("manifest_hash") or "") != cluster.manifest_hash:
        raise ValueError("source cluster manifest hash does not match row")
    if _persisted_manifest_source_refs(payload) != member_refs:
        raise ValueError("source cluster manifest refs do not match members")
    coverage = payload.get("coverage")
    parts = payload.get("parts")
    if (
        not isinstance(coverage, dict)
        or int(coverage.get("source_count") or 0) != expected_count
        or not isinstance(parts, list)
        or len(parts) != int(cluster.expected_part_count or 0)
        or int(coverage.get("part_count") or 0) != len(parts)
    ):
        raise ValueError("source cluster manifest coverage is incomplete")
    source_hashes = payload.get("source_hashes")
    if not isinstance(source_hashes, dict) or {
        str(key): str(value) for key, value in source_hashes.items()
    } != {
        str(member.source_ref): str(member.source_sha256)
        for member in members
    }:
        raise ValueError("source cluster member hashes do not match manifest")
    return members, payload


async def _load_complete_cluster_messages(
    db: AsyncSession,
    *,
    cluster: SourceClusterRecord,
    adapter: SemanticGroupAgentAdapter,
) -> tuple[list[SourceMessage], list[SourceClusterMemberRecord]]:
    members, _payload = await _validated_cluster_members(
        db,
        cluster=cluster,
        adapter=adapter,
    )
    message_ids = [
        int(str(member.source_id)) for member in members
    ]
    message_by_id = await load_source_messages(db, message_ids)
    if set(message_by_id) != set(message_ids):
        raise ValueError("source cluster WeChat message set is incomplete")
    messages = [message_by_id[source_id] for source_id in message_ids]
    if not _same_business_scope(messages, adapter=adapter):
        raise ValueError("source cluster crosses agent business scope")
    if any(
        adapter.business_date_resolver(message) != cluster.business_date
        for message in messages
    ):
        raise ValueError("source cluster business date does not match members")

    persisted_state_by_ref = {
        str(item.get("source_ref") or ""): str(item.get("source_state") or "")
        for item in (_payload.get("sources") or [])
        if isinstance(item, dict)
    }
    verification_snapshots = []
    for message, member in zip(messages, members):
        snapshot = snapshot_semantic_source_message(message)
        # 批次落库后某成员被撤回时，其 parsed_data_json 新增了 _source_recall，
        # 直接按原样校验会因 source_state 由 active 变 recalled 导致清单指纹不符，
        # 进而卡死同批其余有效成员的带提示重排（#4210）。仅在核对持久化清单连续性时
        # 临时剥离该成员的 _source_recall 核对原内容未篡改；真正入队前仍由下游剔除已撤回成员。
        if (
            _is_recalled_message(message)
            and persisted_state_by_ref.get(str(member.source_ref)) != "recalled"
        ):
            raw_payload = _json_object(snapshot.parsed_data_json)
            if "_source_recall" in raw_payload:
                stripped = {key: value for key, value in raw_payload.items() if key != "_source_recall"}
                snapshot = type(snapshot)(
                    id=snapshot.id,
                    source_message_id=snapshot.source_message_id,
                    group_name=snapshot.group_name,
                    sender=snapshot.sender,
                    msg_type=snapshot.msg_type,
                    content=snapshot.content,
                    image_paths_json=snapshot.image_paths_json,
                    parsed_data_json=json.dumps(stripped, ensure_ascii=False) if stripped else None,
                    wechat_timestamp=snapshot.wechat_timestamp,
                )
        verification_snapshots.append(snapshot)
    current_manifest = await build_semantic_group_manifest(
        verification_snapshots,
        adapter=adapter,
        business_date=cluster.business_date,
        visual_view_dir=_REQUEUE_PREFLIGHT_VIEW_DIR,
        include_derived_views=False,
    )
    if current_manifest.unavailable_part_refs:
        raise ValueError("source cluster attachment preflight failed")
    if (
        current_manifest.agent_name != cluster.agent_name
        or current_manifest.scope != cluster.source_scope
        or current_manifest.cluster_id != cluster.cluster_id
        or current_manifest.manifest_hash != cluster.manifest_hash
        or list(current_manifest.source_refs)
        != [str(member.source_ref) for member in members]
        or len(current_manifest.parts)
        != int(cluster.expected_part_count or 0)
    ):
        raise ValueError("current sources do not match persisted cluster manifest")
    if any(
        current_manifest.source_sha256(str(member.source_ref))
        != str(member.source_sha256)
        for member in members
    ):
        raise ValueError("current source hash does not match persisted member")
    return messages, members


def _same_business_scope(
    messages: list[SourceMessage],
    *,
    adapter: SemanticGroupAgentAdapter,
) -> bool:
    if not messages:
        return False
    dates = {
        adapter.business_date_resolver(message)
        for message in messages
    }
    group_names = {message.group_name for message in messages}
    return (
        len(dates) == 1
        and None not in dates
        and len(group_names) == 1
        and all(
            message.group_name in adapter.runtime_spec.group_names
            for message in messages
        )
    )


async def queue_business_agent_semantic_message(
    *,
    message: SourceMessage,
    db: AsyncSession,
    adapter: SemanticGroupAgentAdapter,
    image_format: str | None,
    image_tier: str | None,
    queue_reason: str,
) -> ParseAttempt:
    if _is_recalled_message(message):
        return ParseAttempt(
            wechat_message_id=message.id,
            parser_version="business_agent_semantic_queue.v1",
            status="skipped",
            parsed_type=message.parsed_type or "source_recall",
            parsed_data_json=message.parsed_data_json,
        )
    business_date = adapter.business_date_resolver(message)
    if business_date is None:
        task = ParseAttempt(
            wechat_message_id=message.id,
            parser_version="business_agent_semantic_queue.v1",
            status="failed",
            parsed_type=adapter.runtime_spec.queue_parsed_type,
            error="business_agent_semantic_source_missing_business_date",
        )
        await save_parse_state(
            message,
            "failed",
            parsed_type=adapter.runtime_spec.queue_parsed_type,
            parsed_data_json=stable_json(
                {
                    "schema_version": "business_agent_technical_failure.v1",
                    "runtime": SEMANTIC_RUNTIME_VERSION,
                    "failure_category": "source_contract",
                    "reason": "missing_business_date",
                    "source_ref": f"wechat:{message.id}",
                }
            ),
            parse_confidence=None,
        )
        # 读单出错记在这条消息上（读单状态写回之后）。
        return await record_parse_failure(task, message=message)

    local_path = await load_group_agent_primary_local_path_async(message)
    payload = build_group_agent_queue_payload(
        queue_parsed_type=adapter.runtime_spec.queue_parsed_type,
        business_date=business_date,
        local_path=local_path,
        image_format=image_format,
        image_tier=image_tier,
        source_message_id=message.source_message_id,
        extra_payload={
            "runtime": SEMANTIC_RUNTIME_VERSION,
            "queue_reason": queue_reason,
            "msg_type": message.msg_type,
            "group_name": message.group_name,
            "sender": message.sender,
            "content": message.content,
        },
    )
    return await queue_group_agent_message(
        message=message,
        db=db,
        parser_version="business_agent_semantic_queue.v1",
        queue_parsed_type=adapter.runtime_spec.queue_parsed_type,
        pending_parse_status=adapter.runtime_spec.pending_parse_status,
        payload=payload,
        confidence=1.0,
    )


async def _has_unfinished_latest_read(db: AsyncSession, messages: list[SourceMessage]) -> bool:
    """这批来源里有没有一条，最近一次读单没读成（技术失败、等重试、被替换或没跑完）。"""

    latest: dict[str, str] = {}
    for member, _cluster in await source_history(source_refs=[f"wechat:{int(item.id)}" for item in messages]):
        latest.setdefault(str(member.source_ref), str(member.coverage_status or ""))
    return any(status in SOURCE_TECHNICAL_FAILURE_STATUSES | {"pending", "running"} for status in latest.values())


async def _prepare_requeue_messages(
    db: AsyncSession,
    *,
    messages: list[SourceMessage],
    adapter: SemanticGroupAgentAdapter,
    queue_reason: str,
    audit: dict[str, Any],
) -> dict[int, dict[str, Any]]:
    messages = [message for message in messages if not _is_recalled_message(message)]
    if not messages:
        return {}
    if not audit.get("recovery_execution_id") and await _has_unfinished_latest_read(db, messages):
        # 上一次没读成的来源，不论按消息还是按批次重排都重新读：不沿用那次没读成的结果，
        # 也不按“与已跑完那次相同”跳过，免得没读过的消息被当成补充证据收掉。
        audit = {**audit, "recovery_execution_id": uuid4().hex}
    prepared: dict[int, dict[str, Any]] = {}
    # 已在排队、还没处理的来源：沿用原来的排队时间和批次（这次重排的来源都并进那一批），只把这次的
    # 提示、点名来源并进去，免得连续重排一直刷新排队时间、安静期永远到不了。
    queued_by_id = {
        int(message.id): parse_group_agent_json_blob(message.parsed_data_json)
        for message in messages if message.parse_status == adapter.runtime_spec.pending_parse_status
    }
    batch = next((item["reprocess_audit"]["source_cluster_row_id"] for item in queued_by_id.values()
                  if isinstance(item.get("reprocess_audit"), dict)
                  and "source_cluster_row_id" in item["reprocess_audit"]), audit.get("source_cluster_row_id"))
    # Resolve every source and serialize every payload before changing any
    # message/task row.  A missing attachment or malformed source therefore
    # cannot leave a half-requeued cluster in the caller's transaction.
    for message in messages:
        local_path = await load_group_agent_primary_local_path_async(
            message
        )
        queued = queued_by_id.get(int(message.id), {})
        # 这条消息现有的提示和点名来源，凡是重排都带上：不论它现在是排着、等重试还是技术失败
        # （失败只改状态、排队记录还在）。已经办完离队的消息排队记录换成了结果，自然没有。
        current = queued or parse_group_agent_json_blob(message.parsed_data_json)
        prior = current.get("reprocess_audit") if isinstance(current.get("reprocess_audit"), dict) else {}
        # 还在排队、没被领走的重做，新的提示、点名来源并进去，不拒收（#4179：原来按排队计划号、提示有无拒收，
        # 值班台六次重排都撞“该来源已有其他重做在排队”；排队的来源一律会被下一轮读掉，没有要等的别的计划）。
        message_audit = {
            **audit,
            **({"source_cluster_row_id": batch} if batch is not None else {}),
            **({"owner_hint": "\n".join(dict.fromkeys(
                line for hint in (prior.get("owner_hint"), audit.get("owner_hint")) if hint
                for line in str(hint).splitlines()))}
               if prior.get("owner_hint") or audit.get("owner_hint") else {}),
            **({"named_source_refs": sorted({*prior.get("named_source_refs", ()), *audit.get("named_source_refs", ())})}
               if prior.get("named_source_refs") or audit.get("named_source_refs") else {}),
            # 这次重读是替哪几张待审单做的：读完由新结果接替它们，不论这批来源的分组变没变。
            **({"rerun_review_ids": sorted({*prior.get("rerun_review_ids", ()), *audit.get("rerun_review_ids", ())})}
               if prior.get("rerun_review_ids") or audit.get("rerun_review_ids") else {}),
        }
        if message_audit.get("owner_hint"):
            message_audit["previous_projection"] = prior.get("previous_projection") or {
                "parsed_type": message.parsed_type,
                "parsed_data_json": message.parsed_data_json,
                "parse_status": message.parse_status,
                "parse_confidence": message.parse_confidence,
            }
        payload = build_group_agent_queue_payload(
            queue_parsed_type=adapter.runtime_spec.queue_parsed_type,
            business_date=adapter.business_date_resolver(message),
            local_path=local_path,
            image_format=None,
            image_tier=None,
            source_message_id=message.source_message_id,
            extra_payload={
                "runtime": SEMANTIC_RUNTIME_VERSION,
                "queue_reason": queue_reason,
                "reprocess_audit": message_audit,
                "msg_type": message.msg_type,
                "group_name": message.group_name,
                "sender": message.sender,
                "content": message.content,
            },
        )
        if queued.get("queued_at"):
            payload["queued_at"] = queued["queued_at"]
        prepared[int(message.id)] = {
            "parsed_data_json": stable_json(payload),
            "expected_modified": message.modified,
        }
    return prepared


async def _publish_requeue_plan(
    prepared: dict[int, dict[str, Any]], *, adapter: SemanticGroupAgentAdapter,
) -> list[int]:
    await source_message_store().queue_parse_states(
        prepared,
        parse_status=adapter.runtime_spec.pending_parse_status,
        parsed_type=adapter.runtime_spec.queue_parsed_type,
    )
    return list(prepared)


async def _requeue_messages(
    db: AsyncSession,
    *,
    messages: list[SourceMessage],
    adapter: SemanticGroupAgentAdapter,
    queue_reason: str,
    audit: dict[str, Any],
) -> list[int]:
    prepared = await _prepare_requeue_messages(
        db, messages=messages, adapter=adapter, queue_reason=queue_reason, audit=audit,
    )
    return await _publish_requeue_plan(prepared, adapter=adapter)


async def _newer_completed_cluster_id(
    db: AsyncSession,
    *,
    cluster: SourceClusterRecord,
    members: list[SourceClusterMemberRecord],
) -> int | None:
    """Return a newer exact-source success that supersedes this replay target."""

    if not members:
        return None
    anchor = members[0]
    anchored = await list_members(
        source_refs=[anchor.source_ref],
        source_kind=anchor.source_kind,
        source_ids=[anchor.source_id],
    )
    candidate_ids = {item.cluster_id for item in anchored if item.cluster_id > int(cluster.id)}
    if not candidate_ids:
        return None
    ordered_refs = {(int(item.ordinal), str(item.source_ref)) for item in members}
    candidates = await list_clusters(
        ids=candidate_ids,
        id_above=int(cluster.id),
        agent_name=cluster.agent_name,
        statuses=["completed"],
        blobs=("result_json",),
        members=True,
        newest_first=True,
    )
    for candidate in candidates:
        # 原来那句“结果里 scoped_reprocess 没有或为 0 才算”。
        if _json_object(candidate.result_json).get("scoped_reprocess") not in (None, 0, False):
            continue
        if int(candidate.expected_source_count or 0) != len(members):
            continue
        if len(candidate.members) == len(members) and all(
            (int(item.ordinal), str(item.source_ref)) in ordered_refs for item in candidate.members
        ):
            return int(candidate.id)
    return None


# 来源还有批次在跑或等写账时，由那一批自己收尾（它重写决定时会先放掉过期的“写入中”），这里不插手。
_LIVE_CLUSTER_STATUSES = ("pending", "retry_pending", "running", "awaiting_owner_apply", "promotion_running")


async def recover_abandoned_decision_applies(db: AsyncSession, *, agent_name: str) -> list[int]:
    """只管发现：写账写到一半进程没了（发布重启、断电）、超时还停在“写入中”的来源，交给重做入口接着读完。

    为什么：12-07 16:43 发布重启打断 20828 的写入，决定一直“写入中”，没人来重做就永远停着（#3865）。
    协调员 12-09 定：保留自动发现，不再自己判断决定状态、不再自己作废和重排——没有在跑或等写账的批次、
    也没进待审的，按来源最近那一批交 ``requeue_business_agent_semantic_cluster``（技术补救），
    作废和重读都由那里的同一条规则办。每个读单程序领活前和清过期批次一起跑。返回重排的消息号。
    """

    from .decision_journal import _apply_stale
    from .agent_runtime_bindings import binding_for_agent
    from .read_decision_store import list_decisions
    from .business_agent_wechat_review_experience import OPEN_WECHAT_REVIEW_STATUSES

    stale = {int(row.source_id) for row in await list_decisions(
        agent_name=agent_name, state="applying", source_kind="wechat", blobs=())
        if _apply_stale({"apply_started_at": row.apply_started_at}) and str(row.source_id or "").isdigit()}
    binding = binding_for_agent(agent_name) if stale else None
    if binding is None:
        return []
    live = {int(cluster.id) for cluster in await list_clusters(
        agent_name=agent_name, statuses=_LIVE_CLUSTER_STATUSES, blobs=())}
    busy = {int(member.source_id) for member in await list_members(source_kind="wechat", source_ids=sorted(stale))
            if str(member.source_id or "").isdigit() and int(member.cluster_id) in live}
    busy |= {int(review.wechat_message_id) for review in await list_wechat_reviews(
        source_ids=sorted(stale), statuses=sorted(OPEN_WECHAT_REVIEW_STATUSES))}
    by_cluster: dict[int, list[int]] = {}
    for source_id in sorted(stale - busy):
        cluster = await latest_cluster_for_source(f"wechat:{source_id}", agent_name=agent_name, blobs=())
        if cluster is not None:
            by_cluster.setdefault(int(cluster.id), []).append(source_id)
    requeued: list[int] = []
    for cluster_row_id, source_ids in by_cluster.items():
        try:
            result = await requeue_business_agent_semantic_cluster(
                db=db, cluster_row_id=cluster_row_id, adapter=binding.adapter, actor="runtime",
                reason="apply_abandoned_mid_write", force_new_execution=True, unfinished_source_ids=tuple(source_ids))
            requeued += result.get("requeued_message_ids") or []
        except Exception:  # noqa: BLE001 - 这一批接不上，下一轮巡检仍会报没读完，由值班台看
            logger.exception("abandoned apply requeue failed: cluster %s sources %s", cluster_row_id, source_ids)
    if requeued:
        logger.warning("recovered abandoned decision applies, requeued wechat sources: %s", requeued)
    return requeued


async def requeue_business_agent_semantic_sources(
    *,
    db: AsyncSession,
    message_ids: list[int],
    adapter: SemanticGroupAgentAdapter,
    actor: str,
    reason: str,
) -> dict[str, Any]:
    """Requeue an explicit compatible source set.

    This legacy-compatible helper validates existence and business scope, but
    caller-supplied IDs are not proof that a persisted SourceCluster is
    complete.  Operational recovery must use
    :func:`requeue_business_agent_semantic_cluster` instead.
    """

    source_ids = list(
        dict.fromkeys(
            value
            for item in message_ids
            if (value := int(item)) > 0
        )
    )
    if not source_ids:
        raise ValueError("source message set is empty")
    if len(source_ids) > 100:
        raise ValueError("source message set exceeds bounded limit")
    messages = by_message_time((await load_source_messages(db, source_ids)).values())
    if {message.id for message in messages} != set(source_ids):
        raise ValueError("source message set is incomplete")
    if not _same_business_scope(messages, adapter=adapter):
        raise ValueError("source message set crosses agent business scope")
    active_messages = [message for message in messages if not _is_recalled_message(message)]
    requeued = await _requeue_messages(
        db,
        messages=active_messages,
        adapter=adapter,
        queue_reason="business_agent_semantic_source_set_reprocess",
        audit={
            "actor": str(actor or "operator"),
            "reason": str(reason or "explicit_source_set_reprocess"),
            "source_message_ids": [int(message.id) for message in active_messages],
        },
    )
    return {
        "agent_name": adapter.agent_name,
        "business_date": adapter.business_date_resolver(messages[0]),
        "requeued_message_ids": requeued,
        "source_count": len(requeued),
        "queue_reason": "business_agent_semantic_source_set_reprocess",
        "persistent_cluster_completeness_proven": False,
    }


class _NoTechnicalFailure(ValueError):
    """技术补救重排时，这批来源最近一次读都已不是技术失败。"""


async def _prepare_cluster_requeue(
    *,
    db: AsyncSession,
    cluster_row_id: int,
    adapter: SemanticGroupAgentAdapter,
    actor: str,
    reason: str,
    force_new_execution: bool = False,
    hint: str | None = None,
    named_source_ids: list[int] | tuple[int, ...] = (),
    rerun_review_id: int | None = None,
    unfinished_source_ids: tuple[int, ...] = (),
) -> tuple[dict[int, dict[str, Any]], dict[str, Any]]:
    """Atomically requeue the ordered members of one persisted cluster.

    The immutable SourceCluster is the queue authority.  No Review or formal
    business row is mutated here.  Every current source and attachment is
    preflighted against the stored manifest before the first message/task
    mutation occurs.  Technical recovery (``force_new_execution``) requeues
    only members whose latest coverage is still a technical failure; members
    already settled or in flight under any cluster keep that result.
    """

    cluster = await get_cluster(int(cluster_row_id))
    if cluster is None:
        raise ValueError("source cluster not found")
    messages, members = await _load_complete_cluster_messages(
        db,
        cluster=cluster,
        adapter=adapter,
    )
    newer_cluster_id = await _newer_completed_cluster_id(
        db,
        cluster=cluster,
        members=members,
    )
    if newer_cluster_id is not None:
        raise ValueError(
            "source cluster has newer completed replacement:"
            f"{newer_cluster_id}"
        )
    skipped_refs: list[str] = []
    if force_new_execution:
        # A forced fresh read must not repeat sources that already completed,
        # await a Review or run under another cluster.
        failed = {*await latest_source_technical_failures(
            db,
            source_refs=[str(member.source_ref) for member in members],
        ), *(f"wechat:{int(item)}" for item in unfinished_source_ids)}
        skipped_refs = [
            str(member.source_ref)
            for member in members
            if str(member.source_ref) not in failed
        ]
        messages = [
            message
            for message, member in zip(messages, members)
            if str(member.source_ref) in failed
        ]
    # 已撤回成员不可重排回队列；必须在清决定和组装重排计划前剔除（#4210）。
    recalled_refs = [f"wechat:{int(message.id)}" for message in messages if _is_recalled_message(message)]
    if recalled_refs:
        skipped_refs = [*skipped_refs, *[ref for ref in recalled_refs if ref not in skipped_refs]]
        messages = [message for message in messages if not _is_recalled_message(message)]
    member_ids = {int(member.source_id) for member in members}
    await _settle_source_decisions(db, member_ids, rereading={int(message.id) for message in messages})
    if not messages:
        if force_new_execution:
            raise _NoTechnicalFailure("source cluster has no technically failed member")
        return {}, {
            "agent_name": adapter.agent_name,
            "business_date": cluster.business_date,
            "source_cluster_row_id": int(cluster.id),
            "cluster_id": cluster.cluster_id,
            "manifest_hash": cluster.manifest_hash,
            "requeued_message_ids": [],
            "source_count": 0,
            "queue_reason": "business_agent_semantic_persisted_cluster_reprocess",
            "persistent_cluster_completeness_proven": True,
            "recovery_execution_id": None,
            "skipped_settled_source_refs": skipped_refs,
        }
    named_ids = sorted({int(item) for item in named_source_ids} - member_ids)
    if named_ids:
        # 带提示重做时点名的同群来源（例如隔了一阵发的更正）一起进这一批；只核对真实存在、同群同日。
        named = list((await load_source_messages(db, named_ids)).values())
        if len(named) != len(named_ids) or not _same_business_scope([*messages, *named], adapter=adapter):
            raise ValueError("named sources must exist in the same group and business date as the review")
        named = [message for message in named if not _is_recalled_message(message)]
        named_ids = [int(message.id) for message in named]
        if named:
            messages = by_message_time([*messages, *named])
    audit = {
        "actor": str(actor or "operator"),
        "reason": str(reason or "persisted_source_cluster_reprocess"),
        "source_cluster_row_id": int(cluster.id),
        "cluster_id": cluster.cluster_id,
        "manifest_hash": cluster.manifest_hash,
        "source_refs": [str(member.source_ref) for member in members],
    }
    if named_ids:
        audit["named_source_refs"] = [f"wechat:{item}" for item in named_ids]
    if rerun_review_id is not None:
        audit["rerun_review_ids"] = [int(rerun_review_id)]
    if skipped_refs:
        audit["skipped_settled_source_refs"] = skipped_refs
    if hint:
        # 带提示重做：员工这次识别读到它（知识里的“这批来源的澄清”），执行身份随之更新。
        audit["owner_hint"] = hint
    recovery_execution_id = uuid4().hex if force_new_execution else None
    if recovery_execution_id is not None:
        audit["recovery_execution_id"] = recovery_execution_id
    prepared = await _prepare_requeue_messages(
        db,
        messages=messages,
        adapter=adapter,
        queue_reason="business_agent_semantic_persisted_cluster_reprocess",
        audit=audit,
    )
    return prepared, {
        "agent_name": adapter.agent_name,
        "business_date": cluster.business_date,
        "source_cluster_row_id": int(cluster.id),
        "cluster_id": cluster.cluster_id,
        "manifest_hash": cluster.manifest_hash,
        "requeued_message_ids": list(prepared),
        "source_count": len(prepared),
        "queue_reason": (
            "business_agent_semantic_persisted_cluster_reprocess"
        ),
        "persistent_cluster_completeness_proven": True,
        "recovery_execution_id": recovery_execution_id,
        "skipped_settled_source_refs": skipped_refs,
    }


async def superseded_source_decisions(source_ids: Iterable[int], *, rereading: set[int]) -> list[Any]:
    """重做入口唯一的一条规则：一条来源以最近一次真读成功的那批为准，停着没办完的其余旧决定一律作废。

    为什么（所有者 12-09“是不是一直打补丁”，同意改成一条）：技术故障后的重做三天补过三次，每次旧记录多出
    一种状态就加一段——12-07 发布重启打断 20828 写入，决定停在“写入中”（#3865 领活前扫一遍作废重排）；
    12-09 20881 写账抛错，决定放回“有效”（#4011 重排前作废失败来源的；#4015 结案判断认“后来读成功的那批”）。
    三处都是同一件事：旧的、没办完的决定挡着来源收尾。三段各自的判断都已删（#3865 的扫描只留发现），只留这一条，
    每次重排（技术补救、待审带提示重做、改类重读、写到一半没了的接续）都先过它：
    - 这次要重读的来源（``rereading``）：重读会重新出决定，旧的“有效”和超时“写入中”都作废；
    - 不重读的：以最近一次读完（completed / completed_with_quarantine）、这条来源没被隔离的那批为准，
      比它早建、它的执行里又没用到的“有效”和超时“写入中”决定作废。那批写的账已回读核过（没核过的会隔离）。
    还有批次在跑或等写账的来源不动，由那一批自己收尾；没超时的“写入中”不动（可能正在写）；待审的不动。
    """

    from .decision_journal import _apply_stale
    from .read_decision_store import list_decisions

    ids = sorted({int(item) for item in source_ids})
    if not ids:
        return []
    live: set[int] = set()
    latest: dict[int, tuple[Any, set[str]]] = {}
    for member, cluster in await source_history(source_refs=[f"wechat:{item}" for item in ids], blobs=("result_json",)):
        source_id = int(member.source_id)
        if cluster.status in _LIVE_CLUSTER_STATUSES:
            live.add(source_id)
        result = _json_object(cluster.result_json)
        if (source_id in latest or cluster.created_at is None
                or cluster.status not in {"completed", "completed_with_quarantine"}
                or f"wechat:{source_id}" in (result.get("source_quarantined_refs") or ())):
            continue
        latest[source_id] = (cluster.created_at, {
            str(item.get("decision_id") or "") for item in result.get("executions") or () if isinstance(item, dict)
        })
    superseded = []
    for row in await list_decisions(source_kind="wechat", source_ids=ids, states=("current", "applying"), blobs=()):
        source_id = int(row.source_id)
        if source_id in live or (row.state == "applying" and not _apply_stale({"apply_started_at": row.apply_started_at})):
            continue
        reading = latest.get(source_id)
        if source_id in rereading or (reading is not None and row.created_at is not None
                                      and row.created_at < reading[0] and row.decision_id not in reading[1]):
            superseded.append(row)
    return superseded


async def _settle_source_decisions(db: AsyncSession, source_ids: Iterable[int], *, rereading: set[int]) -> None:
    """按 ``superseded_source_decisions`` 那一条规则作废（重做入口每次重排都先过这里）。"""
    from .business_agent_decision_v2_service import invalidate_decision_v2

    for row in await superseded_source_decisions(source_ids, rereading=rereading):
        await invalidate_decision_v2(db, decision_id=row.decision_id, reason="superseded_by_latest_reading")


async def requeue_business_agent_semantic_cluster(
    *,
    db: AsyncSession,
    cluster_row_id: int,
    adapter: SemanticGroupAgentAdapter,
    actor: str,
    reason: str,
    force_new_execution: bool = False,
    hint: str | None = None,
    named_source_ids: list[int] | tuple[int, ...] = (),
    rerun_review_id: int | None = None,
    unfinished_source_ids: tuple[int, ...] = (),
) -> dict[str, Any]:
    """重做入口：所有重排（技术补救、待审带提示重做、改类重读、写到一半没了的接续）都走这里，先过
    ``_settle_source_decisions`` 那一条规则。``unfinished_source_ids``：发现方核过“没读完、也没进待审”的来源，
    技术补救时和技术失败的一起重读。"""
    try:
        prepared, result = await _prepare_cluster_requeue(
            db=db, cluster_row_id=cluster_row_id, adapter=adapter, actor=actor, reason=reason,
            force_new_execution=force_new_execution, hint=hint, named_source_ids=named_source_ids,
            rerun_review_id=rerun_review_id, unfinished_source_ids=unfinished_source_ids,
        )
    except _NoTechnicalFailure:
        # 同一条规则的另一半：没有要重读的来源，就以最近一次读成功的那批为准，经结案判断重新收尾（12-09 20881）。
        restored = await restore_source_cluster_projection(db=db, cluster_row_id=cluster_row_id, adapter=adapter)
        if not restored["restored"]:
            raise
        return {**restored, "requeued_message_ids": [], "source_count": 0}
    await _publish_requeue_plan(prepared, adapter=adapter)
    return result


def _cluster_result_has_decision(
    cluster: SourceClusterRecord,
    *,
    decision_id: str | frozenset[str],
) -> bool:
    decision_ids = {decision_id} if isinstance(decision_id, str) else decision_id
    result = _json_object(cluster.result_json)
    executions = result.get("executions")
    return bool(
        isinstance(executions, list)
        and any(
            isinstance(item, dict)
            and str(item.get("decision_id") or "") in decision_ids
            for item in executions
        )
    )


async def _decision_lineage(db: AsyncSession, decision_id: str) -> tuple[str, ...]:
    """人工答复后重新投影的待审单换了 Decision；沿 supersedes 链回到簇里记的那个（新的在前）。"""

    from .read_decision_store import get_decision

    lineage, current = [decision_id], decision_id
    for _ in range(20):
        row = await get_decision(current)
        current = row.supersedes_decision_id if row is not None else None
        if not current or current in lineage:
            break
        lineage.append(str(current))
    return tuple(lineage)


async def resolve_business_agent_semantic_review_cluster(
    *,
    db: AsyncSession,
    review_id: int,
    adapter: SemanticGroupAgentAdapter,
) -> tuple[WechatReview, SourceClusterRecord]:
    """Resolve one current semantic Review to one exact persisted cluster.

    Candidate ``source_refs`` may cover only part of the source episode, so
    they are lookup anchors rather than the requeue set.  Exact Decision
    provenance in the persisted cluster result must close the relation.
    Legacy Reviews have no such provenance and deliberately fail closed.
    """

    review = await get_wechat_review(int(review_id))
    if review is None:
        raise ValueError("review not found")
    if review.review_status != "pending":
        raise ValueError("only pending reviews can be reprocessed")
    payload = _review_payload(review)
    if payload.get("schema_version") != REVIEW_VERSION:
        raise ValueError(
            "legacy review cannot resolve a complete persisted source cluster"
        )
    decision_id = _semantic_review_decision_id(review)
    if decision_id is None:
        raise ValueError("semantic review is missing Decision provenance")
    raw_source_refs = payload.get("source_refs")
    if not isinstance(raw_source_refs, list) or not raw_source_refs:
        raise ValueError("semantic review source refs are missing")
    source_refs = list(
        dict.fromkeys(str(item) for item in raw_source_refs)
    )
    if any(_wechat_source_id(item) is None for item in source_refs):
        raise ValueError("semantic review contains a non-WeChat source ref")

    cluster_ids = sorted(
        {member.cluster_id for member in await list_members(source_refs=source_refs)}
    )
    if not cluster_ids:
        raise ValueError("semantic review persisted source cluster not found")
    candidate_clusters = await list_clusters(
        ids=cluster_ids,
        agent_name=adapter.agent_name,
        blobs=BLOB_FIELDS,
        members=True,
    )
    # The newest Decision of the lineage that a cluster recorded owns the
    # case; an older cluster that only recorded a superseded ancestor was
    # replaced by the regrouping that produced the newer Decision.
    matches: list[SourceClusterRecord] = []
    for lineage_decision_id in await _decision_lineage(db, decision_id):
        matches = [
            cluster
            for cluster in candidate_clusters
            if _cluster_result_has_decision(
                cluster,
                decision_id=lineage_decision_id,
            )
        ]
        if matches:
            break
    if not matches:
        raise ValueError("semantic review persisted source cluster not found")
    if len(matches) > 1:
        # A rerun that keeps the same pending case records the same Decision in
        # a new cluster of the very same sources; those are one case, newest wins.
        member_sets = {
            frozenset(str(member.source_ref) for member in item.members)
            for item in matches
        }
        if len(member_sets) != 1:
            raise ValueError("semantic review persisted source cluster is ambiguous")
    cluster = max(matches, key=lambda item: int(item.id))
    members, _payload = await _validated_cluster_members(
        db,
        cluster=cluster,
        adapter=adapter,
    )
    member_refs = {str(member.source_ref) for member in members}
    if not set(source_refs).issubset(member_refs):
        raise ValueError("semantic review refs cross persisted source cluster")
    if f"wechat:{int(review.wechat_message_id)}" not in member_refs:
        raise ValueError("semantic review primary source is outside cluster")
    return review, cluster


async def requeue_business_agent_semantic_review(
    *,
    db: AsyncSession,
    review_id: int,
    adapter: SemanticGroupAgentAdapter,
    reviewer: str,
    reason: str,
    hint: str | None = None,
    named_source_ids: list[int] | tuple[int, ...] = (),
) -> dict[str, Any]:
    review, cluster = await resolve_business_agent_semantic_review_cluster(
        db=db,
        review_id=review_id,
        adapter=adapter,
    )
    result = await requeue_business_agent_semantic_cluster(
        db=db,
        cluster_row_id=int(cluster.id),
        adapter=adapter,
        actor=reviewer,
        reason=reason,
        hint=hint,
        named_source_ids=named_source_ids,
        rerun_review_id=int(review_id),
    )
    return {
        "review_id": review_id,
        # Requeue is operational recovery, not a human resolution.  The
        # Decision/Review projection lifecycle reconciles this pending Review
        # only after the complete cluster produces a new terminal result.
        "review_status": review.review_status,
        "requeued_message_ids": result["requeued_message_ids"],
        "parse_task_ids": [],
        "source_cluster_row_id": int(cluster.id),
        "cluster_id": cluster.cluster_id,
        "manifest_hash": cluster.manifest_hash,
        "persistent_cluster_completeness_proven": True,
    }


REVIEW_HINT_MAX_CHARS = 1000


async def requeue_review_with_hint(
    *, db: AsyncSession, review_id: int, hint: str, actor: str, source_message_ids: list[int] | None = None,
) -> dict[str, Any]:
    """任何一张待审单带一段文字提示重新识别；链路由待审单自己的员工决定，不分销售、加工、生长。

    ``source_message_ids``：提示里点名、要一起取证的同群来源消息（不在原来这批里的才加进来）。
    点名的是同群另一天的来源：只作参考写进提示，不把那天的批次放回队列重读。为什么（#4179，12-14）：
    原来让那天的批次带同一段提示先重读、本单等它读完再读，那天一停在待审本单就永远等着；
    今天的提示带进那天的批次，还凭空开出假待审（20923 上的 8527）。员工要核那天的单据用只读工具查。
    """

    from .agent_runtime_bindings import binding_for_agent
    from .read_decision_store import get_decision

    text = str(hint or "").strip()
    if not text or len(text) > REVIEW_HINT_MAX_CHARS:
        raise ValueError(f"hint must be 1-{REVIEW_HINT_MAX_CHARS} characters")
    review = await get_wechat_review(int(review_id))
    if review is None:
        raise ValueError("review not found")
    decision_id = _semantic_review_decision_id(review)
    agent_name = decision_id and getattr(await get_decision(decision_id), "agent_name", None)
    binding = binding_for_agent(str(agent_name or ""))
    if binding is None:
        raise ValueError("review has no semantic agent to rerun")
    adapter = binding.adapter
    anchor = await load_source_message(db, int(review.wechat_message_id))
    same_day: list[int] = []
    other_day: list[str] = []
    for item in dict.fromkeys(int(value) for value in source_message_ids or []):
        named = await load_source_message(db, item)
        if named is not None and _is_recalled_message(named):
            continue
        if (named is not None and anchor is not None and named.group_name == anchor.group_name
                and adapter.business_date_resolver(named) != adapter.business_date_resolver(anchor)):
            other_day.append(f"wechat:{item}（{adapter.business_date_resolver(named)}）")
        else:
            same_day.append(item)
    if other_day:
        text += f"\n同群另一天的来源 {'、'.join(other_day)} 只作参考，本次不重读那天的消息，要核那天的单据用只读工具查。"
    return await requeue_business_agent_semantic_review(
        db=db, review_id=int(review.id), adapter=adapter,
        reviewer=actor, reason="hinted_reprocess", hint=text, named_source_ids=same_day,
    )


def _source_ids_from_refs(source_refs: Any) -> list[int]:
    output: list[int] = []
    for source_ref in source_refs if isinstance(source_refs, list) else []:
        prefix, separator, raw = str(source_ref or "").partition(":")
        if prefix == "wechat" and separator == ":" and raw.isdigit():
            output.append(int(raw))
    return output


async def restore_source_cluster_projection(
    *,
    db: AsyncSession,
    cluster_row_id: int,
    adapter: SemanticGroupAgentAdapter,
) -> dict[str, Any]:
    """一批来源与已跑完的那次完全相同、员工跳过不再跑时，把那次的结果投回来源和待审单。

    重排会把整批来源暂时放回队列；不重跑模型和负责方，按那次留下的正式状态复原：仍待审的回到
    待审单，窗口失败隔离的留作技术失败，其余按来源终态推算（已入账的就是已处理）。按待审单编号
    重做、值班带提示重做都经员工的同一个跳过出口走到这里。批次还没跑完（在跑、等重试）时不动。
    """

    cluster = await get_cluster(int(cluster_row_id))
    if cluster is None or cluster.status not in TERMINAL_CLUSTER_STATUSES - {"superseded"}:
        return {"restored": False, "source_message_ids": []}
    members, _manifest = await _validated_cluster_members(
        db,
        cluster=cluster,
        adapter=adapter,
    )
    source_message_ids = [int(member.source_id) for member in members]
    # Sources whose own inference window failed non-retryably are recorded by
    # the cluster as quarantined.  They carry business content no Review
    # covered (live 2026-09-17: a customer return photo/text pair beside a
    # related mail Review), so they stay visible as technical failures.
    try:
        cluster_result = json.loads(str(cluster.result_json or "") or "{}")
    except json.JSONDecodeError:
        cluster_result = {}
    quarantined_source_ids = set(
        _source_ids_from_refs((cluster_result or {}).get("source_quarantined_refs") or [])
    )
    pending_reviews = {
        int(review.wechat_message_id): review
        for review in await list_wechat_reviews(source_ids=source_message_ids, statuses=("pending",))
    }
    context_payload = stable_json(
        {
            "schema_version": "business_agent_source_projection.v3",
            "runtime_fingerprint": str(cluster.runtime_fingerprint),
            "decision_ids": [decision_id for review in pending_reviews.values()
                             if (decision_id := _semantic_review_decision_id(review))],
            "record_types": [str(review.suggested_type or "") for review in pending_reviews.values()],
            "actions": ["review"] if pending_reviews else [],
            "review_context": bool(pending_reviews),
            "review_projection_source_ids": sorted(pending_reviews),
        }
    )
    for source_id in source_message_ids:
        message = await load_source_message(db, source_id)
        if message is None:
            raise ValueError("source cluster WeChat message set is incomplete")
        if _is_recalled_message(message):
            continue
        review = pending_reviews.get(source_id)
        status: str | None = None
        changes: dict[str, Any] = {"parse_confidence": None}
        if review is not None:
            changes.update(parsed_type=review.suggested_type, parsed_data_json=review.suggested_data_json)
            status = "pending_review"
        elif source_id in quarantined_source_ids:
            status = "semantic_quarantined"
        else:
            evidence = await load_wechat_source_terminal_evidence(
                db,
                message_id=source_id,
            )
            terminal, withhold_reason = reduce_source_terminal_status(
                proposed_terminal="parsed",
                **evidence,
            )
            if terminal is None:
                # An active Decision or an open Review still owns this
                # source's lifecycle; it keeps its current status.
                logger.info(
                    "source terminal withheld: message=%s reason=%s",
                    source_id,
                    withhold_reason,
                )
            else:
                changes.update(parsed_type="business_agent_review_context", parsed_data_json=context_payload)
                status = terminal
        await save_parse_state(message, status, **changes)
    return {
        "restored": True,
        "source_cluster_row_id": int(cluster.id),
        "pending_review_ids": sorted(int(review.id) for review in pending_reviews.values()),
        "source_message_ids": source_message_ids,
    }
