"""Transaction-neutral Decision persistence shared by both runtime hosts.

这套老库写法只给通用演示后端（bizhub-common 的小库）用；正式站读单批次、读单决定走 ERPNext 版（source_cluster_store.ErpSourceJournal、read_decision_store.ErpDecisionJournal），正式读单不调这里。
（只指直接拼 SQL 的那几个存取方法；决定的状态机本身正式站照用，由 ERPNext 版继承。）
"""
from __future__ import annotations

import json
from datetime import datetime, timedelta, UTC
from typing import Mapping, Protocol

ACTIVE_STATES = {"current", "review_pending", "applying"}
TERMINAL_STATES = {"consumed", "superseded", "human_overridden", "invalidated"}
DECISION_ACTIONS = {"write", "context", "ignore", "review"}
# “写入中”留了这么久还没收尾，就是执行它的进程半路没了：当没开始过，放回“有效”再来。
# 原来决定和记账同在老库一个事务里，进程没了事务不提交，“写入中”根本不会落库；决定改存 ERPNext 后当场落，
# 要靠这一条补回原来的效果。重来不会重复记账：写账口按来源键认“已办过”。
APPLY_STALE_AFTER = timedelta(minutes=30)


class BusinessAgentDecisionV2Error(RuntimeError):
    pass


class DecisionSql(Protocol):
    async def one(self, sql: str, params: Mapping[str, object]) -> Mapping[str, object] | None: ...
    async def execute(self, sql: str, params: Mapping[str, object]) -> int: ...
    async def flush(self) -> None: ...


def stable_json(value: object) -> str:
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"), default=str)


def utc_now() -> datetime:
    return datetime.now(UTC).replace(tzinfo=None)


def decision_payload(row: Mapping[str, object]) -> dict:
    try:
        value = json.loads(row["decision_json"])
    except (TypeError, ValueError):
        value = {}
    return value if isinstance(value, dict) else {}


def _apply_stale(row: Mapping[str, object]) -> bool:
    started = row.get("apply_started_at") if hasattr(row, "get") else row["apply_started_at"]
    if isinstance(started, str):
        try:
            started = datetime.fromisoformat(started)
        except ValueError:
            return False
    if not isinstance(started, datetime):
        return False
    return utc_now() - started.replace(tzinfo=None) > APPLY_STALE_AFTER


class DecisionJournal:
    def __init__(self, sql: DecisionSql, *, schema_version: str, runtime_fingerprint: str):
        self.sql = sql
        self.schema_version = schema_version
        self.runtime_fingerprint = runtime_fingerprint

    # 存取几处单独成方法：老库版本（演示包照旧用）在这里，ERPNext 版本（读单决定单据）在 read_decision_store 里换掉这几处，
    # 状态机（persist / reserve / finalize / invalidate / supersede_review）只此一份。

    async def _flush(self) -> None:
        await self.sql.flush()

    async def load(self, decision_id: str) -> Mapping[str, object] | None:
        await self._flush()
        return await self.sql.one("SELECT * FROM business_agent_decisions WHERE decision_id=:decision_id LIMIT 1", {"decision_id": decision_id})

    async def _active_for_source(self, source_key: str) -> Mapping[str, object] | None:
        return await self.sql.one("SELECT * FROM business_agent_decisions WHERE source_key=:source_key AND state IN ('current','review_pending','applying') ORDER BY id DESC LIMIT 1", {"source_key": source_key})

    async def _latest_parent(self, *, source_key: str, record_type: str, decision_id: str) -> Mapping[str, object] | None:
        return await self.sql.one("SELECT * FROM business_agent_decisions WHERE source_key=:source_key AND record_type=:record_type AND decision_id!=:decision_id ORDER BY id DESC LIMIT 1", {"source_key": source_key, "record_type": record_type, "decision_id": decision_id})

    async def _insert(self, values: Mapping[str, object]) -> None:
        await self.sql.execute(f"INSERT INTO business_agent_decisions ({', '.join(values)}) VALUES ({', '.join(':'+key for key in values)})", values)

    async def _required(self, decision_id):
        row = await self.load(decision_id)
        if row is None:
            raise BusinessAgentDecisionV2Error("decision_not_found")
        return row

    async def _cas(self, row, values, error, *, actions: tuple[str, ...] | None = None):
        action_predicate = f" AND action IN ({','.join(repr(item) for item in actions)})" if actions else ""
        columns = ", ".join(f"{key}=:{key}" for key in values)
        count = await self.sql.execute(
            f"UPDATE business_agent_decisions SET {columns} WHERE id=:row_id AND state=:previous_state{action_predicate}",
            {**values, "row_id": row["id"], "previous_state": row["state"]})
        if count != 1:
            raise BusinessAgentDecisionV2Error(error)

    async def persist(self, payload: Mapping[str, object]) -> Mapping[str, object]:
        action = str(payload.get("action") or "")
        if action not in DECISION_ACTIONS:
            raise BusinessAgentDecisionV2Error(f"decision_action_invalid:{action}")
        if payload.get("schema_version") != self.schema_version:
            raise BusinessAgentDecisionV2Error("decision_schema_version_invalid")
        if payload.get("runtime_fingerprint") != self.runtime_fingerprint:
            raise BusinessAgentDecisionV2Error("decision_runtime_fingerprint_invalid")
        source_key = str(payload.get("source_key") or "")
        if not source_key:
            raise BusinessAgentDecisionV2Error("decision_source_key_missing")
        await self._flush()
        current = await self._active_for_source(source_key)
        parent = current
        if parent is None:
            parent = await self._latest_parent(source_key=source_key, record_type=str(payload.get("record_type") or ""), decision_id=str(payload.get("decision_id") or ""))
        if current is not None:
            if current["decision_id"] == payload["decision_id"]:
                return current
            if current["state"] == "applying" and _apply_stale(current):
                await self.release(decision_id=str(current["decision_id"]))
                current = await self._active_for_source(source_key)
            if current is not None and current["state"] == "applying":
                raise BusinessAgentDecisionV2Error("decision_apply_in_progress_requires_readback")
            if current is not None:
                await self._cas(current, {"state": "superseded", "invalidated_at": utc_now(), "updated_at": utc_now()}, "decision_supersede_cas_conflict")
        if parent is not None:
            command = decision_payload(parent).get("owner_command")
            payload = {**payload, "supersedes_decision_id": parent["decision_id"], "parent_proposed_payload": command.get("payload") if isinstance(command, dict) else None}
        now = utc_now()
        values = {
            "decision_id": str(payload["decision_id"]), "source_key": source_key,
            "source_kind": str(payload["source_kind"]), "source_id": str(payload["source_id"]) if payload.get("source_id") is not None else None,
            "agent_name": str(payload["agent_name"]), "record_type": str(payload["record_type"]),
            "input_hash": str(payload["observation_hash"]), "observed_facts_hash": str(payload["owner_command_hash"]),
            "evidence_snapshot_hash": str(payload["evidence_hash"]), "formal_state_version": str(payload["formal_state_version"]),
            "policy_version": self.schema_version, "model": str(payload.get("model") or "") or None,
            "action": action, "decision_json": stable_json(payload), "state": "review_pending" if action == "review" else "current",
            "supersedes_decision_id": payload.get("supersedes_decision_id"), "created_at": now, "updated_at": now,
        }
        await self._insert(values)
        return await self._required(values["decision_id"])

    async def reserve(self, *, decision_id: str, command_hash: str, authorized_by: str, allow_context_reconciliation: bool = False):
        row = await self._required(decision_id)
        payload = decision_payload(row)
        context = allow_context_reconciliation and row["action"] == "context" and payload.get("owner_preview_status") == "context_reconcile_ready"
        if row["state"] != "current" or (row["action"] != "write" and not context) or payload.get("owner_command_hash") != command_hash:
            raise BusinessAgentDecisionV2Error("decision_not_authorizable")
        now = utc_now()
        await self._cas(row, {"state": "applying", "authorized_by": authorized_by, "apply_started_at": now, "updated_at": now}, "decision_authorize_cas_conflict", actions=("write", "context") if context else ("write",))
        return await self._required(decision_id)

    async def release(self, *, decision_id: str) -> None:
        """“写入中”放回“有效”（执行中途出错，或进程半路没了），和原来老库回滚的效果一样；不在“写入中”就不动。"""
        row = await self.load(decision_id)
        if row is None or row["state"] != "applying":
            return
        await self._cas(row, {"state": "current", "authorized_by": None, "apply_started_at": None, "updated_at": utc_now()},
                        "decision_release_cas_conflict")

    async def finalize(self, *, decision_id: str, readback: Mapping[str, object] | None, consumed_by: str):
        row = await self._required(decision_id)
        payload = decision_payload(row)
        expected = "applying" if row["action"] == "write" or (row["action"] == "context" and payload.get("owner_preview_status") == "context_reconcile_ready") else "current"
        if row["state"] != expected or row["action"] == "review":
            raise BusinessAgentDecisionV2Error(f"decision_not_finalizable:{row['state']}:{row['action']}")
        payload["readback"] = readback
        payload["finalized_at"] = utc_now().isoformat()
        now = utc_now()
        await self._cas(row, {"state": "consumed", "consumed_by": consumed_by, "consumed_at": now, "updated_at": now, "decision_json": stable_json(payload)}, "decision_finalize_cas_conflict")
        return await self._required(decision_id)

    async def invalidate(self, *, decision_id: str, reason: str, owner_effect_retracted: bool = False) -> None:
        row = await self.load(decision_id)
        allowed = ACTIVE_STATES | ({"consumed"} if owner_effect_retracted else set())
        if row is None or row["state"] not in allowed:
            return
        payload = decision_payload(row)
        payload["invalidation"] = {"reason": reason, "at": utc_now().isoformat()}
        await self._cas(row, {"state": "invalidated", "invalidated_at": utc_now(), "updated_at": utc_now(), "decision_json": stable_json(payload)}, "decision_invalidate_cas_conflict")

    async def supersede_review(self, *, decision_id: str, source_kind: str, source_id: int, reason: str) -> bool:
        row = await self.load(decision_id)
        if row is None or row["source_kind"] != source_kind or row["source_id"] != str(source_id) or row["state"] in TERMINAL_STATES:
            return False
        if row["state"] == "applying":
            raise BusinessAgentDecisionV2Error("decision_apply_in_progress_requires_readback")
        if row["state"] not in ACTIVE_STATES:
            return False
        now = utc_now()
        payload = decision_payload(row)
        payload["lifecycle_reconciliation"] = {"version": "business_agent_review_source_reconciliation.v1", "reason": reason, "previous_state": row["state"], "next_state": "superseded", "reconciled_at": now.isoformat()}
        await self._cas(row, {"state": "superseded", "invalidated_at": now, "updated_at": now, "decision_json": stable_json(payload)}, "decision_supersede_cas_conflict")
        return True
