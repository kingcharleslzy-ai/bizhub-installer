"""流程账本：记在 ERPNext 扩展包的单据“BizHub Workflow Run”（流程任务）上（消息块读单线第二轮）。

一次执行一张单；步骤、产物是它的两张子表；流程定义不再单独一张表，开单时原样记进单上的“流程定义”JSON 栏。
对外函数名、参数、返回形状照旧（返回对象的属性名和老模型一样），``db`` 参数留着不用。
- 执行号 ``id``＝单号（自增数字）；步骤、产物的 ``id``＝它在本单子表里的行序号（从 1 起）。
- 业务挂接（老 ``workflow_business_links``）记成产物子表里种类为 ``business_link`` 的一行，不算进产物数。
- 时刻：对外仍是世界时、不带时区；单上存站点时间（北京时间）。
- 改单一律先读整张单、在这份上改、再原样保存（``frappe.client.save``）：ERPNext 拿单上的修改时间和库里比，
  对不上就拒，等于原来的“比对原状态再写”。

ERPNext 客户端从运维模块登记的组合能力取（运维模块依赖本模块，不能反过来直接引用），
做法和值班台待办同一处（``platform.message_operations.duty_todo_store``）。
"""

from __future__ import annotations

import json
import math
import weakref
from collections.abc import Mapping, Sequence
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Any, Iterable
from zoneinfo import ZoneInfo

from backend.config import settings
from backend.timeutils import utc_now

WORKFLOW_RUN_STATUSES = {"queued", "running", "success", "warning", "failed", "blocked", "skipped", "dry_run", "abandoned"}
TERMINAL_WORKFLOW_STATUSES = {"success", "warning", "failed", "blocked", "skipped", "dry_run", "abandoned"}
DATA_CHANGE_KINDS = {"read_only", "candidate_output", "live_write", "ops_mutation"}

# Stale-run sweep: a running record whose executor vanished is closed as
# "abandoned" only after a grace window, so a slow-but-alive executor and a
# normally queued run are never touched.
STALE_LEASE_GRACE_MIN_SECONDS = 600.0
STALE_READONLY_GRACE_SECONDS = 600.0
STALE_RUN_DEFAULT_TIMEOUT_SECONDS = 1800.0
STALE_RUN_SWEEP_BATCH_LIMIT = 200
# 排队超过这么久、期间无人认领或改动的记录：执行方早已退回且业务多已由其他途径收尾。
STALE_QUEUED_IDLE_SECONDS = 24 * 3600.0

DOCTYPE = "BizHub Workflow Run"
STEP_DOCTYPE = "BizHub Workflow Step"
ARTIFACT_DOCTYPE = "BizHub Workflow Artifact"
BUSINESS_LINK_ARTIFACT_TYPE = "business_link"
_LIST_FIELDS = ["name", "workflow_id", "status", "environment", "actor_kind", "actor_ref", "trigger_ref", "dedupe_key",
                "commit_short", "input_summary_json", "output_summary_json", "error_category", "error_detail",
                "backup_refs_json", "started_at", "finished_at", "creation", "modified"]
_MUTATE_ATTEMPTS = 3


class WorkflowLedgerUnavailable(RuntimeError):
    """ERPNext 流程任务读写不通：这一次不记、不领，下次再来（不许退回老库）。"""


class WorkflowRunConflict(RuntimeError):
    """比对再写没对上：别人先改了这张流程任务。"""


class _SaveConflict(Exception):
    """保存时单上的修改时间和库里对不上：别人先改了这张单。"""


# ----------------------------------------------------------------- 返回对象（属性名和老模型一样）


@dataclass(eq=False)
class WorkflowDefinitionRecord:
    workflow_id: str
    module: str = ""
    title: str = ""
    owner: str = ""
    trigger_kind: str = "manual"
    runner_kind: str = "manual"
    runner_ref: str = ""
    script_registry_name: str | None = None
    data_change_kind: str = "read_only"
    policy_snapshot: str = "read_only"
    can_write_live: bool = False
    requires_clean_worktree: bool = False
    requires_live_db_backup: bool = False
    requires_operator_approval: bool = False
    official_sources_json: str = "[]"
    forbidden_sources_json: str = "[]"
    docs_refs_json: str = "[]"
    notes: str = ""
    is_active: bool = True
    created_at: datetime | None = None
    updated_at: datetime | None = None

    def to_json(self) -> str:
        payload = {key: value for key, value in self.__dict__.items() if key not in {"created_at", "updated_at"}}
        return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


@dataclass(eq=False)
class WorkflowStepRecord:
    id: int
    run_id: int
    step_key: str = ""
    title: str = ""
    status: str = "running"
    runner_ref: str = ""
    input_ref: str = ""
    output_ref: str = ""
    error_detail: str | None = None
    started_at: datetime | None = None
    finished_at: datetime | None = None
    name: str = ""


@dataclass(eq=False)
class WorkflowArtifactRecord:
    id: int
    run_id: int
    step_id: int | None = None
    artifact_type: str = "other"
    storage_kind: str = "path"
    artifact_ref: str = ""
    checksum: str | None = None
    redaction_level: str = "summary_only"
    summary_json: str = "{}"
    created_at: datetime | None = None
    name: str = ""


@dataclass(eq=False)
class WorkflowBusinessLinkRecord:
    id: int
    run_id: int
    entity_type: str = ""
    entity_id: str = ""
    table_name: str = ""
    row_id: str = ""
    source_message_id: str | None = None
    relationship: str = "evidence"
    summary_json: str = "{}"
    created_at: datetime | None = None


@dataclass(eq=False)
class WorkflowRunRecord:
    id: int
    workflow_id: str = ""
    status: str = "queued"
    environment: str = "local"
    actor_kind: str = "manual"
    actor_ref: str = ""
    trigger_ref: str = ""
    dedupe_key: str | None = None
    commit_short: str | None = None
    input_summary_json: str = "{}"
    output_summary_json: str = "{}"
    error_category: str | None = None
    error_detail: str | None = None
    backup_refs_json: str = "[]"
    definition_json: str = ""
    artifact_count: int = 0
    started_at: datetime | None = None
    finished_at: datetime | None = None
    created_at: datetime | None = None
    updated_at: datetime | None = None
    steps: list[WorkflowStepRecord] = field(default_factory=list)
    artifacts: list[WorkflowArtifactRecord] = field(default_factory=list)
    business_links: list[WorkflowBusinessLinkRecord] = field(default_factory=list)
    modified: str = ""
    # 整张单（读的是整张单时才有）：改单时在这份上改、带着它的修改时间保存。
    doc: dict[str, Any] | None = field(default=None, repr=False)


# 本进程里同一个执行号只给一个对象（同老库会话的身份表）：收尾后调用方手里那个对象跟着变。
_LIVE_RUNS: "weakref.WeakValueDictionary[int, WorkflowRunRecord]" = weakref.WeakValueDictionary()
# 流程定义不单独存表：本进程登记过的定义，开单时原样记到单上。
_DEFINITIONS: dict[str, WorkflowDefinitionRecord] = {}


# ----------------------------------------------------------------- 时刻、JSON


def _json_dumps(value: Any, *, empty: Any) -> str:
    payload = empty if value is None else value
    return json.dumps(payload, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def _json_loads(text: str | None, *, empty: Any) -> Any:
    if not text:
        return empty
    try:
        return json.loads(text)
    except json.JSONDecodeError:
        return empty


def _site_zone() -> ZoneInfo:
    return ZoneInfo(settings.business_timezone)


def _site(value: datetime | None) -> str | None:
    """世界时（不带时区当世界时）→ 单上存的站点时间。"""
    if value is None:
        return None
    instant = value if value.tzinfo is not None else value.replace(tzinfo=timezone.utc)
    return instant.astimezone(_site_zone()).replace(tzinfo=None).isoformat(sep=" ")


def _utc(value: Any) -> datetime | None:
    """单上的站点时间 → 世界时、不带时区。"""
    if value is None or value == "":
        return None
    if isinstance(value, datetime):
        instant = value
    else:
        try:
            instant = datetime.fromisoformat(str(value).strip().replace(" ", "T"))
        except ValueError:
            return None
    if instant.tzinfo is None:
        instant = instant.replace(tzinfo=_site_zone())
    return instant.astimezone(timezone.utc).replace(tzinfo=None)


def _validate_status(status: str) -> str:
    normalized = str(status or "").strip()
    if normalized not in WORKFLOW_RUN_STATUSES:
        raise ValueError(f"unknown workflow status: {status}")
    return normalized


def _validate_data_change_kind(kind: str) -> str:
    normalized = str(kind or "read_only").strip()
    if normalized not in DATA_CHANGE_KINDS:
        raise ValueError(f"unknown workflow data_change_kind: {kind}")
    return normalized


# ----------------------------------------------------------------- 连 ERPNext


def _operations(symbol: str) -> Any:
    from backend.architecture.profile_registry import get_runtime_registry

    return get_runtime_registry().resolve_capability("platform.operations.composition", symbol)


def _ledger_errors() -> tuple[type[BaseException], ...]:
    return _operations("LedgerError"), _operations("LedgerUnavailable")


@asynccontextmanager
async def _erp():
    from backend.kernel.runtime.public import acting_agent

    try:
        # 流程任务账是平台自己的账：钥匙取平台写账账号，不跟着调用方的助手走（总监是只读账号，写不进）。
        with acting_agent(None):
            erp = _operations("ErpClient").from_settings()
    except _ledger_errors() as exc:
        raise WorkflowLedgerUnavailable(f"ERPNext 流程任务连不上：{exc}") from exc
    try:
        yield erp
    finally:
        await erp.close()


async def _get_doc(run_id: Any) -> dict[str, Any] | None:
    """整张单（带步骤、产物），直读账本；没有这张单返回 None。"""
    try:
        number = int(run_id)
    except (TypeError, ValueError):
        return None
    if number <= 0:
        return None
    ledger_error = _operations("LedgerError")
    async with _erp() as erp:
        try:
            return await erp.get(DOCTYPE, str(number), live=True)
        except ledger_error as exc:
            if getattr(exc, "status_code", None) == 404:
                return None
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {number} 读不到：{exc}") from exc
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {number} 读不到：{exc}") from exc


async def _insert_doc(doc: Mapping[str, Any]) -> dict[str, Any]:
    """建一张单并整张读回（拿到单号、子表行号和修改时间）。"""
    async with _erp() as erp:
        try:
            row = await erp.insert(DOCTYPE, {key: value for key, value in doc.items() if value is not None})
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务写不进去：{exc}") from exc
    fresh = await _get_doc(row.get("name"))
    if fresh is None:
        raise WorkflowLedgerUnavailable("ERPNext 流程任务建了但读不回")
    return fresh


async def _save(doc: Mapping[str, Any]) -> dict[str, Any]:
    """整张单原样保存（带着读出时的修改时间）；对不上抛 ``_SaveConflict``。返回存好的整张单。"""
    try:
        async with _erp() as erp:
            saved = await erp.call("frappe.client.save", doc=dict(doc))
    except _ledger_errors() as exc:
        # 保存被拒：库里那张的修改时间已经变了就是别人先改了；没变就是别的毛病，照实报不可用。
        current = await _get_doc(doc.get("name"))
        if current is None or str(current.get("modified") or "") != str(doc.get("modified") or ""):
            raise _SaveConflict(str(exc)) from exc
        raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {doc.get('name')} 存不进去：{exc}") from exc
    if not isinstance(saved, dict) or not saved.get("name"):
        fresh = await _get_doc(doc.get("name"))
        if fresh is None:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {doc.get('name')} 存了但读不回")
        return fresh
    return saved


async def _mutate(run_id: int, change) -> dict[str, Any]:
    """不带比对的改法（收尾、记步骤、挂产物）：读整张、改、存；被别人抢先改了就在新的那份上重来。"""
    for _attempt in range(_MUTATE_ATTEMPTS):
        doc = await _get_doc(run_id)
        if doc is None:
            raise ValueError(f"unknown workflow run: {run_id}")
        change(doc)
        try:
            return await _save(doc)
        except _SaveConflict:
            continue
    raise WorkflowLedgerUnavailable(f"ERPNext 流程任务 {run_id} 连着 {_MUTATE_ATTEMPTS} 次被别人抢先改，没存上")


async def _list(filters: list, *, fields: list[str] | None = None, order_by: str = "name desc",
                limit: int | None = None) -> list[dict[str, Any]]:
    async with _erp() as erp:
        try:
            if limit:
                rows = await erp.read_method("frappe.client.get_list", doctype=DOCTYPE, fields=fields or _LIST_FIELDS,
                                             filters=filters, order_by=order_by, limit_page_length=int(limit))
                if not isinstance(rows, list):
                    raise _operations("LedgerUnavailable")("账本返回不完整：流程任务列表")
                return rows
            return await erp.list(DOCTYPE, fields=fields or _LIST_FIELDS, filters=filters, order_by=order_by, live=True)
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务读不到：{exc}") from exc


async def _count(filters: list) -> int:
    async with _erp() as erp:
        try:
            return int(await erp.read_method("frappe.client.get_count", doctype=DOCTYPE, filters=filters) or 0)
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程任务数不出：{exc}") from exc


# ----------------------------------------------------------------- 单 ↔ 返回对象


def _text(value: Any, default: str = "") -> str:
    return default if value is None else str(value)


def _step(run_id: int, row: Mapping[str, Any]) -> WorkflowStepRecord:
    return WorkflowStepRecord(
        id=int(row.get("idx") or 0), run_id=run_id, step_key=_text(row.get("step_key")), title=_text(row.get("title")),
        status=_text(row.get("status"), "running"), runner_ref=_text(row.get("runner_ref")),
        input_ref=_text(row.get("input_ref")), output_ref=_text(row.get("output_ref")),
        error_detail=row.get("error_detail") or None, started_at=_utc(row.get("started_at")),
        finished_at=_utc(row.get("finished_at")), name=_text(row.get("name")),
    )


def _artifact(run_id: int, row: Mapping[str, Any], step_ids: Mapping[str, int]) -> WorkflowArtifactRecord:
    step_key = _text(row.get("step_key"))
    return WorkflowArtifactRecord(
        id=int(row.get("idx") or 0), run_id=run_id, step_id=step_ids.get(step_key) if step_key else None,
        artifact_type=_text(row.get("artifact_type"), "other"), storage_kind=_text(row.get("storage_kind"), "path"),
        artifact_ref=_text(row.get("artifact_ref")), checksum=row.get("checksum") or None,
        redaction_level=_text(row.get("redaction_level"), "summary_only"),
        summary_json=_text(row.get("summary_json"), "{}") or "{}", created_at=_utc(row.get("creation")),
        name=_text(row.get("name")),
    )


def _business_link(run_id: int, row: Mapping[str, Any]) -> WorkflowBusinessLinkRecord:
    data = _json_loads(row.get("summary_json"), empty={})
    data = data if isinstance(data, dict) else {}
    return WorkflowBusinessLinkRecord(
        id=int(row.get("idx") or 0), run_id=run_id, entity_type=_text(data.get("entity_type")),
        entity_id=_text(data.get("entity_id")), table_name=_text(data.get("table_name")),
        row_id=_text(data.get("row_id")), source_message_id=data.get("source_message_id"),
        relationship=_text(data.get("relationship"), "evidence") or "evidence",
        summary_json=_json_dumps(data.get("summary") or {}, empty={}), created_at=_utc(row.get("creation")),
    )


def _run(doc: Mapping[str, Any], *, full: bool = False) -> WorkflowRunRecord:
    """``full``：读的是整张单（带子表），返回对象带上整张单，改单时在它上面改。"""
    run_id = int(doc["name"])
    values: dict[str, Any] = dict(
        workflow_id=_text(doc.get("workflow_id")), status=_text(doc.get("status"), "queued"),
        environment=_text(doc.get("environment"), "local"), actor_kind=_text(doc.get("actor_kind"), "manual"),
        actor_ref=_text(doc.get("actor_ref")), trigger_ref=_text(doc.get("trigger_ref")),
        dedupe_key=doc.get("dedupe_key") or None, commit_short=doc.get("commit_short") or None,
        input_summary_json=_text(doc.get("input_summary_json"), "{}") or "{}",
        output_summary_json=_text(doc.get("output_summary_json"), "{}") or "{}",
        error_category=doc.get("error_category") or None, error_detail=doc.get("error_detail") or None,
        backup_refs_json=_text(doc.get("backup_refs_json"), "[]") or "[]",
        started_at=_utc(doc.get("started_at")), finished_at=_utc(doc.get("finished_at")),
        created_at=_utc(doc.get("creation")), updated_at=_utc(doc.get("modified")),
        modified=_text(doc.get("modified")),
    )
    if "definition_json" in doc:
        values["definition_json"] = _text(doc.get("definition_json"))
    if full:
        steps = [_step(run_id, row) for row in doc.get("steps") or []]
        step_ids = {step.step_key: step.id for step in steps if step.step_key}
        rows = list(doc.get("artifacts") or [])
        values.update(
            steps=steps,
            artifacts=[_artifact(run_id, row, step_ids) for row in rows
                       if row.get("artifact_type") != BUSINESS_LINK_ARTIFACT_TYPE],
            business_links=[_business_link(run_id, row) for row in rows
                            if row.get("artifact_type") == BUSINESS_LINK_ARTIFACT_TYPE],
            doc=dict(doc),
        )
        values["artifact_count"] = len(values["artifacts"])
    run = _LIVE_RUNS.get(run_id)
    if run is None:
        run = WorkflowRunRecord(id=run_id, **values)
        _LIVE_RUNS[run_id] = run
    else:
        for key, value in values.items():
            setattr(run, key, value)
    return run


async def get_workflow_run(run_id: Any) -> WorkflowRunRecord | None:
    """整张流程任务（带步骤、产物），直读账本；没有就是 None。"""
    doc = await _get_doc(run_id)
    return _run(doc, full=True) if doc is not None else None


async def save_workflow_run_doc(doc: Mapping[str, Any]) -> WorkflowRunRecord:
    """比对再写：带着读出时修改时间的整张单保存；被别人抢先改了抛 ``WorkflowRunConflict``。"""
    try:
        return _run(await _save(doc), full=True)
    except _SaveConflict as exc:
        raise WorkflowRunConflict(str(exc)) from exc


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


async def list_workflow_runs(
    db: Any = None,
    *,
    workflow_id: str | None = None,
    actor_ref: str | None = None,
    environment: str | None = None,
    statuses: Iterable[str] | None = None,
    trigger_refs: Iterable[str] | None = None,
    trigger_prefix: str | None = None,
    dedupe_key: str | None = None,
    updated_since: datetime | None = None,
    order_by: str = "name desc",
    limit: int | None = None,
) -> list[WorkflowRunRecord]:
    """按流程、发起方、环境、状态、触发（一组原值或前缀）、防重键、改动时刻查流程任务（不带步骤、产物）。
    ``order_by`` 用单上的栏名（执行号＝``name``、改动时刻＝``modified``）。"""
    filters: list = []
    if workflow_id is not None:
        filters.append(["workflow_id", "=", workflow_id])
    if actor_ref is not None:
        filters.append(["actor_ref", "=", actor_ref])
    if environment is not None:
        filters.append(["environment", "=", environment])
    if statuses is not None:
        wanted = sorted({str(status) for status in statuses if status})
        if not wanted:
            return []
        filters.append(["status", "in", wanted])
    refs: set[str] | None = None
    if trigger_refs is not None:
        refs = {str(ref) for ref in trigger_refs}
        if not refs:
            return []
        filters.append(["trigger_ref", "in", sorted(refs)])
    if trigger_prefix is not None:
        filters.append(["trigger_ref", "like", _escape_like(trigger_prefix) + "%"])
    if dedupe_key is not None:
        filters.append(["dedupe_key", "=", dedupe_key])
    if updated_since is not None:
        filters.append(["modified", ">=", _site(updated_since)])
    rows = await _list(filters, order_by=order_by, limit=limit)
    runs = [_run(row) for row in rows]
    # 文字匹配里大小写、全半角可能放宽：按原值再精确核一遍。
    if refs is not None:
        runs = [run for run in runs if run.trigger_ref in refs]
    if trigger_prefix is not None:
        runs = [run for run in runs if run.trigger_ref.startswith(trigger_prefix)]
    return runs


# ----------------------------------------------------------------- 对外写口（名字、参数、返回照旧）


async def ensure_workflow_definition(
    db: Any,
    *,
    workflow_id: str,
    module: str,
    title: str,
    owner: str = "ops",
    trigger_kind: str = "manual",
    runner_kind: str = "manual",
    runner_ref: str = "",
    script_registry_name: str | None = None,
    data_change_kind: str = "read_only",
    policy_snapshot: str = "read_only",
    can_write_live: bool = False,
    requires_clean_worktree: bool = False,
    requires_live_db_backup: bool = False,
    requires_operator_approval: bool = False,
    official_sources: Sequence[str] | None = None,
    forbidden_sources: Sequence[str] | None = None,
    docs_refs: Sequence[str] | None = None,
    notes: str = "",
    is_active: bool = True,
) -> WorkflowDefinitionRecord:
    """登记流程定义（本进程里），开单时原样记进那张单的“流程定义”栏；不再单独存表。"""
    normalized_id = str(workflow_id or "").strip()
    if not normalized_id:
        raise ValueError("workflow_id is required")
    data_change_kind = _validate_data_change_kind(data_change_kind)
    now = utc_now()
    previous = _DEFINITIONS.get(normalized_id)
    definition = WorkflowDefinitionRecord(
        workflow_id=normalized_id,
        module=str(module or ""),
        title=str(title or ""),
        owner=str(owner or ""),
        trigger_kind=str(trigger_kind or "manual"),
        runner_kind=str(runner_kind or "manual"),
        runner_ref=str(runner_ref or ""),
        script_registry_name=script_registry_name,
        data_change_kind=data_change_kind,
        policy_snapshot=str(policy_snapshot or data_change_kind),
        can_write_live=bool(can_write_live),
        requires_clean_worktree=bool(requires_clean_worktree),
        requires_live_db_backup=bool(requires_live_db_backup),
        requires_operator_approval=bool(requires_operator_approval),
        official_sources_json=_json_dumps(list(official_sources or []), empty=[]),
        forbidden_sources_json=_json_dumps(list(forbidden_sources or []), empty=[]),
        docs_refs_json=_json_dumps(list(docs_refs or []), empty=[]),
        notes=str(notes or ""),
        is_active=bool(is_active),
        created_at=previous.created_at if previous is not None else now,
        updated_at=now,
    )
    _DEFINITIONS[normalized_id] = definition
    return definition


def workflow_definition(workflow_id: str) -> WorkflowDefinitionRecord | None:
    return _DEFINITIONS.get(str(workflow_id or "").strip())


def _run_doc(
    *,
    workflow_id: str,
    environment: str,
    actor_kind: str,
    actor_ref: str,
    trigger_ref: str,
    commit_short: str | None,
    input_summary: Mapping[str, Any] | None,
    backup_refs: Sequence[str] | None,
    status: str,
    started_at: datetime | None,
) -> dict[str, Any]:
    definition = _DEFINITIONS.get(workflow_id)
    if definition is None:
        raise ValueError(f"unknown workflow_id: {workflow_id}")
    return {
        "doctype": DOCTYPE,
        "workflow_id": workflow_id,
        "status": status,
        "environment": str(environment or "local"),
        "actor_kind": str(actor_kind or "manual"),
        "actor_ref": str(actor_ref or ""),
        "trigger_ref": str(trigger_ref or ""),
        "commit_short": commit_short,
        "input_summary_json": _json_dumps(dict(input_summary or {}), empty={}),
        "output_summary_json": "{}",
        "backup_refs_json": _json_dumps(list(backup_refs or []), empty=[]),
        "definition_json": definition.to_json(),
        "started_at": _site(started_at or utc_now()),
    }


async def insert_workflow_run(doc: Mapping[str, Any]) -> WorkflowRunRecord:
    return _run(await _insert_doc(doc), full=True)


async def start_workflow_run(
    db: Any,
    *,
    workflow_id: str,
    environment: str = "local",
    actor_kind: str = "manual",
    actor_ref: str = "",
    trigger_ref: str = "",
    commit_short: str | None = None,
    input_summary: Mapping[str, Any] | None = None,
    backup_refs: Sequence[str] | None = None,
    status: str = "running",
    started_at: datetime | None = None,
) -> WorkflowRunRecord:
    status = _validate_status(status)
    doc = _run_doc(workflow_id=workflow_id, environment=environment, actor_kind=actor_kind, actor_ref=actor_ref,
                   trigger_ref=trigger_ref, commit_short=commit_short, input_summary=input_summary,
                   backup_refs=backup_refs, status=status, started_at=started_at)
    return await insert_workflow_run(doc)


async def finish_workflow_run(
    db: Any,
    *,
    run_id: int,
    status: str,
    output_summary: Mapping[str, Any] | None = None,
    error_category: str | None = None,
    error_detail: str | None = None,
    artifact_count: int | None = None,
    finished_at: datetime | None = None,
) -> WorkflowRunRecord:
    """收尾。产物数按单上挂的产物行算（``artifact_count`` 只为兼容老调用，不另存）。"""
    status = _validate_status(status)

    def change(doc: dict[str, Any]) -> None:
        doc["status"] = status
        doc["output_summary_json"] = _json_dumps(dict(output_summary or {}), empty={})
        doc["error_category"] = error_category
        doc["error_detail"] = error_detail
        if status in TERMINAL_WORKFLOW_STATUSES and not doc.get("finished_at"):
            doc["finished_at"] = _site(finished_at or utc_now())

    return _run(await _mutate(int(run_id), change), full=True)


def _task_lease_state(run: WorkflowRunRecord) -> dict[str, Any] | None:
    """Return the fenced task lease this run carries, or None for plain runs."""
    try:
        state = json.loads(run.output_summary_json or "")["task"]
        valid = (
            isinstance(state, dict) and state.get("version") == 1
            and isinstance(state.get("token"), str) and bool(state["token"])
            and math.isfinite(float(state["lease_until"]))
        )
    except (ValueError, TypeError, KeyError):
        return None
    return state if valid else None


def _stale_run_reason(run: WorkflowRunRecord, now: datetime) -> str | None:
    """Explain why this running record is dead, or None while it may still be alive.

    Leased tasks (task store runs) are judged by their expired lease plus a
    grace of twice the lease duration (at least 10 minutes). Lease-less
    workflow records are judged by started_at plus their declared
    timeout_seconds (default 30 minutes) plus a 10-minute grace. Queued runs
    are normal queueing until they sit untouched for 24 hours; then nobody
    will claim them again (the executor released them and moved on).
    """
    if run.status == "queued":
        idle_since = run.updated_at or run.started_at
        if idle_since is None or now <= idle_since + timedelta(seconds=STALE_QUEUED_IDLE_SECONDS):
            return None
        return (
            f"排队超过 {int(STALE_QUEUED_IDLE_SECONDS // 3600)} 小时无人认领（最后变动于 {idle_since.isoformat()}），"
            "由周期兜底改判为已中断；同一请求再来仍可重新认领。"
        )
    state = _task_lease_state(run)
    if state is not None:
        lease_until = datetime.fromtimestamp(float(state["lease_until"]), tz=timezone.utc).replace(tzinfo=None)
        try:
            lease_seconds = float(state.get("lease_seconds") or 0)
        except (TypeError, ValueError):
            lease_seconds = 0.0
        grace = timedelta(seconds=max(2.0 * lease_seconds, STALE_LEASE_GRACE_MIN_SECONDS))
        if now <= lease_until + grace:
            return None
        return (
            f"执行租约过期未收尾：租约到期于 {lease_until.isoformat()}，"
            f"已超过宽限 {int(grace.total_seconds())} 秒仍无人续期或写终态，由周期兜底改判为已中断。"
        )
    input_summary = _json_loads(run.input_summary_json, empty={})
    timeout_seconds = STALE_RUN_DEFAULT_TIMEOUT_SECONDS
    if isinstance(input_summary, dict):
        try:
            candidate = float(input_summary["timeout_seconds"])
        except (KeyError, TypeError, ValueError):
            candidate = 0.0
        if math.isfinite(candidate) and candidate > 0:
            timeout_seconds = candidate
    if run.started_at is None:
        return None
    deadline = run.started_at + timedelta(
        seconds=timeout_seconds + STALE_READONLY_GRACE_SECONDS,
    )
    if now <= deadline:
        return None
    return (
        f"无租约工作流超过 timeout_seconds（{int(timeout_seconds)} 秒）加 "
        f"{int(STALE_READONLY_GRACE_SECONDS)} 秒宽限仍无终态（开始于 {run.started_at.isoformat()}），"
        "由周期兜底改判为已中断。"
    )


async def abandon_stale_workflow_runs(
    db: Any,
    *,
    now: datetime | None = None,
    batch_limit: int = STALE_RUN_SWEEP_BATCH_LIMIT,
) -> int:
    """Close running records nobody will ever finish; never delete or rewrite them.

    Only status/finished_at/error fields move to the terminal "abandoned"
    state. Input, output and checkpoint bytes stay untouched, so a later claim
    of the same request key still sees its readback fence. At most
    ``batch_limit`` (capped at 200) running records are examined per call.
    """
    effective_now = now or utc_now()
    limit = max(1, min(int(batch_limit or STALE_RUN_SWEEP_BATCH_LIMIT), STALE_RUN_SWEEP_BATCH_LIMIT))
    candidates = await list_workflow_runs(statuses=("running", "queued"),
                                          order_by="started_at asc, name asc", limit=limit)
    abandoned = 0
    for listed in candidates:
        listed_status, listed_output = listed.status, listed.output_summary_json
        reason = _stale_run_reason(listed, effective_now)
        if reason is None:
            continue
        # Guarded like a task transition: a reclaim that landed between the
        # read above and this write keeps its fresh lease and wins.
        doc = await _get_doc(listed.id)
        if doc is None or doc.get("status") != listed_status or (doc.get("output_summary_json") or "{}") != listed_output:
            continue
        doc.update(status="abandoned", error_category="interrupted", error_detail=reason,
                   finished_at=_site(effective_now))
        try:
            _run(await _save(doc), full=True)
        except _SaveConflict:
            continue
        abandoned += 1
    return abandoned


async def record_workflow_step(
    db: Any,
    *,
    run_id: int,
    step_key: str,
    title: str = "",
    status: str = "success",
    runner_ref: str = "",
    input_ref: str = "",
    output_ref: str = "",
    error_detail: str | None = None,
    started_at: datetime | None = None,
    finished_at: datetime | None = None,
) -> WorkflowStepRecord:
    status = _validate_status(status)
    row = {
        "doctype": STEP_DOCTYPE,
        "step_key": str(step_key or ""),
        "title": str(title or ""),
        "status": status,
        "runner_ref": str(runner_ref or ""),
        "input_ref": str(input_ref or ""),
        "output_ref": str(output_ref or ""),
        "error_detail": error_detail,
        "started_at": _site(started_at or utc_now()),
        "finished_at": _site(finished_at or (utc_now() if status in TERMINAL_WORKFLOW_STATUSES else None)),
    }
    count: dict[str, int] = {}

    def change(doc: dict[str, Any]) -> None:
        doc["steps"] = [*(doc.get("steps") or []), dict(row)]
        count["index"] = len(doc["steps"])

    run = _run(await _mutate(int(run_id), change), full=True)
    return run.steps[count["index"] - 1]


async def attach_workflow_artifact(
    db: Any,
    *,
    run_id: int,
    artifact_type: str,
    artifact_ref: str,
    step_id: int | None = None,
    storage_kind: str = "path",
    checksum: str | None = None,
    redaction_level: str = "summary_only",
    summary: Mapping[str, Any] | None = None,
) -> WorkflowArtifactRecord:
    index: dict[str, int] = {}

    def change(doc: dict[str, Any]) -> None:
        steps = doc.get("steps") or []
        step_key = ""
        if step_id is not None:
            step = next((row for row in steps if int(row.get("idx") or 0) == int(step_id)), None)
            if step is None:
                raise ValueError(f"unknown workflow step: {step_id}")
            step_key = str(step.get("step_key") or "")
        doc["artifacts"] = [*(doc.get("artifacts") or []), {
            "doctype": ARTIFACT_DOCTYPE,
            "step_key": step_key,
            "artifact_type": str(artifact_type or "other"),
            "storage_kind": str(storage_kind or "path"),
            "artifact_ref": str(artifact_ref or ""),
            "checksum": checksum,
            "redaction_level": str(redaction_level or "summary_only"),
            "summary_json": _json_dumps(dict(summary or {}), empty={}),
        }]
        index["at"] = len(doc["artifacts"])

    run = _run(await _mutate(int(run_id), change), full=True)
    row = (run.doc or {}).get("artifacts")[index["at"] - 1]
    artifact = next(item for item in run.artifacts if item.name == str(row.get("name") or ""))
    if step_id is not None:
        artifact.step_id = int(step_id)
    return artifact


async def link_workflow_business_entity(
    db: Any,
    *,
    run_id: int,
    entity_type: str,
    entity_id: str,
    table_name: str = "",
    row_id: str = "",
    source_message_id: str | None = None,
    relationship: str = "evidence",
    summary: Mapping[str, Any] | None = None,
) -> WorkflowBusinessLinkRecord:
    """业务挂接记成产物子表里种类为 ``business_link`` 的一行（栏位整份记在摘要里）。"""
    link = {
        "entity_type": str(entity_type or ""),
        "entity_id": str(entity_id or ""),
        "table_name": str(table_name or ""),
        "row_id": str(row_id or ""),
        "source_message_id": source_message_id,
        "relationship": str(relationship or "evidence"),
        "summary": dict(summary or {}),
    }
    index: dict[str, int] = {}

    def change(doc: dict[str, Any]) -> None:
        doc["artifacts"] = [*(doc.get("artifacts") or []), {
            "doctype": ARTIFACT_DOCTYPE,
            "artifact_type": BUSINESS_LINK_ARTIFACT_TYPE,
            "storage_kind": BUSINESS_LINK_ARTIFACT_TYPE,
            "artifact_ref": f"{link['table_name'] or link['entity_type']}#{link['row_id'] or link['entity_id']}",
            "redaction_level": "summary_only",
            "summary_json": _json_dumps(link, empty={}),
        }]
        index["at"] = len(doc["artifacts"])

    run = _run(await _mutate(int(run_id), change), full=True)
    row = (run.doc or {}).get("artifacts")[index["at"] - 1]
    return _business_link(run.id, row)


async def summarize_workflow_runs(db: Any) -> dict[str, Any]:
    """只读：流程账本的执行次数（按状态）和挂载的证据条数；只表示流程执行，不是业务数量。"""

    status_counts = {}
    for status in sorted(WORKFLOW_RUN_STATUSES):
        count = await _count([["status", "=", status]])
        if count:
            status_counts[status] = count
    async with _erp() as erp:
        try:
            rows = await erp.list(ARTIFACT_DOCTYPE, parent=DOCTYPE, fields=["artifact_type"])
        except _ledger_errors() as exc:
            raise WorkflowLedgerUnavailable(f"ERPNext 流程产物数不出：{exc}") from exc
    artifact_count = sum(1 for row in rows if row.get("artifact_type") != BUSINESS_LINK_ARTIFACT_TYPE)
    return {
        "run_count": sum(status_counts.values()),
        # 只算 success；warning（带警告完成）单列在 status_counts 里，不计成功。
        "success_count": status_counts.get("success", 0),
        "status_counts": status_counts,
        "artifact_count": artifact_count,
    }


async def latest_workflow_run_output(db: Any, *, workflow_id: str, status: str = "success") -> dict[str, Any] | None:
    """某个流程最近一次给定状态执行的 output_summary（没有则 None）。"""

    runs = await list_workflow_runs(workflow_id=workflow_id, statuses=(status,), order_by="name desc", limit=1)
    if not runs:
        return None
    run = runs[0]
    return {
        "run_id": run.id,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
        "output_summary": _json_loads(run.output_summary_json, empty={}),
    }


def workflow_run_to_dict(run: WorkflowRunRecord) -> dict[str, Any]:
    return {
        "id": run.id,
        "workflow_id": run.workflow_id,
        "status": run.status,
        "environment": run.environment,
        "actor_kind": run.actor_kind,
        "actor_ref": run.actor_ref,
        "trigger_ref": run.trigger_ref,
        "commit_short": run.commit_short,
        "input_summary": _json_loads(run.input_summary_json, empty={}),
        "output_summary": _json_loads(run.output_summary_json, empty={}),
        "error_category": run.error_category,
        "error_detail": run.error_detail,
        "backup_refs": _json_loads(run.backup_refs_json, empty=[]),
        "artifact_count": run.artifact_count,
        "started_at": run.started_at.isoformat() if run.started_at else None,
        "finished_at": run.finished_at.isoformat() if run.finished_at else None,
    }
