from __future__ import annotations

import json
from copy import deepcopy
from typing import Any

from backend.architecture.profile_registry import get_runtime_registry

from jsonschema import Draft202012Validator
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .original_source_read import SourceMessage, load_source_message, load_source_messages, save_parse_state
from .business_agent_manual_review import (
    BusinessAgentManualReviewError,
    prepare_business_agent_review_edit,
    apply_business_agent_review_edit,
    answered_owner_written,
    recover_answered_owner,
)
from .business_agent_owner import BusinessAgentOwnerError
from .business_agent_review_alias_remembering import (
    remember_review_confirmed_aliases,
    review_alias_corrections,
)
from .business_agent_review_v2_service import BusinessAgentReviewV2Error
from .business_agent_source_correction_service import BusinessAgentSourceCorrectionError, pending_review_source_correction
from .business_agent_semantic_contract import MaterializedSemanticCandidate, strip_retired_replay_fact_fields
from .business_agent_registry import (
    REVIEW_FIELD_SEGMENT_RE,
    REVIEW_VERSION,
    get_runtime_record_spec,
    fact_leaf_paths,
    is_owner_answerable_review_field,
    normalize_materialized_field_path,
    owner_payload_schema_for_record,
)
from .business_agent_typed_command_compiler import BusinessAgentCompileError
from .public import (
    binding_for_group,
    compiler_policy,
)
from .semantic_fact_helpers import MASTER_ID_FIELD_NAME_FIELDS, MODEL_FORMAL_REF_RE, PARTY_ROLE_BY_FIELD_TOKEN
from .review_todo_store import AnsweredReviewOperation, WechatReview, get_wechat_review, list_reviews, save_review


def finalize_binding_for_review(message: SourceMessage, record_type: str) -> Any | None:
    """答复落账后的同批来源收尾：只用这条消息实际所在群的 Agent。

    同一种单据（如领料）可能由不同群的 Agent 产生；按单据类型去找会拿到别的群的
    收尾逻辑（加工群的领料曾被派去交易台账收尾，因“来源跨业务范围”报错而落不了账）。
    """

    binding = binding_for_group(str(message.group_name or ""))
    if binding is None or record_type not in binding.draft_record_types or binding.finalize_review_linked_context is None:
        return None
    return binding


class AnsweredReviewExecutionError(ValueError):
    def __init__(self, code: str, message: str):
        super().__init__(message)
        self.code = code
        self.message = message


_IDENTIFIER_FIELD_SUFFIXES = {
    "party": ("_party_id",),
    "product": ("product_id",),
    "spec": ("product_spec_id",),
    "unit": ("_unit_id",),
    "material": ("material_item_id",),
}

_AI_PATROL_SCOPE = "codex_patrol"


def _json_object(raw: str | None, *, code: str) -> dict[str, Any]:
    try:
        payload = json.loads(raw or "{}")
    except (TypeError, ValueError, json.JSONDecodeError) as exc:
        raise AnsweredReviewExecutionError(code, "Review payload is not valid JSON") from exc
    if not isinstance(payload, dict):
        raise AnsweredReviewExecutionError(code, "Review payload must be an object")
    return payload


def _decode_pointer_token(raw: str) -> str:
    if "~" in raw:
        index = 0
        while index < len(raw):
            if raw[index] == "~" and (
                index + 1 >= len(raw) or raw[index + 1] not in {"0", "1"}
            ):
                raise AnsweredReviewExecutionError(
                    "answered_review_json_pointer_invalid",
                    "JSON pointer contains an invalid escape",
                )
            index += 2 if raw[index] == "~" else 1
    return raw.replace("~1", "/").replace("~0", "~")


def _pointer_target(
    payload: dict[str, Any], pointer: str, *, allow_missing_leaf: bool = False
) -> tuple[dict[str, Any] | list[Any], str | int, Any]:
    if not pointer.startswith("/") or pointer == "/":
        raise AnsweredReviewExecutionError(
            "answered_review_json_pointer_invalid",
            "JSON pointer must identify one existing payload field",
        )
    tokens = [_decode_pointer_token(item) for item in pointer[1:].split("/")]
    current: Any = payload
    for token in tokens[:-1]:
        if isinstance(current, dict):
            if token not in current:
                raise AnsweredReviewExecutionError(
                    "answered_review_json_pointer_missing",
                    f"JSON pointer path does not exist: {pointer}",
                )
            current = current[token]
        elif isinstance(current, list):
            if not token.isdigit() or int(token) >= len(current):
                raise AnsweredReviewExecutionError(
                    "answered_review_json_pointer_missing",
                    f"JSON pointer path does not exist: {pointer}",
                )
            current = current[int(token)]
        else:
            raise AnsweredReviewExecutionError(
                "answered_review_json_pointer_missing",
                f"JSON pointer path does not exist: {pointer}",
            )
    final_token = tokens[-1]
    if isinstance(current, dict):
        if final_token not in current and not allow_missing_leaf:
            raise AnsweredReviewExecutionError(
                "answered_review_json_pointer_missing",
                f"JSON pointer field does not exist: {pointer}",
            )
        return current, final_token, current.get(final_token)
    if isinstance(current, list):
        if not final_token.isdigit() or int(final_token) >= len(current):
            raise AnsweredReviewExecutionError(
                "answered_review_json_pointer_missing",
                f"JSON pointer field does not exist: {pointer}",
            )
        index = int(final_token)
        return current, index, current[index]
    raise AnsweredReviewExecutionError(
        "answered_review_json_pointer_missing",
        f"JSON pointer field does not exist: {pointer}",
    )


def _set_existing_pointer(payload: dict[str, Any], pointer: str, value: Any) -> Any:
    parent, key, previous = _pointer_target(payload, pointer)
    parent[key] = deepcopy(value)
    return previous


def _answered_review_payload_schema(record_type: str) -> dict[str, Any]:
    schema = owner_payload_schema_for_record(record_type)
    for provenance_field in ("source_refs", "formal_context"):
        schema["properties"].pop(provenance_field)
        schema["required"].remove(provenance_field)
    return schema


def _apply_answered_field_updates(
    payload: dict[str, Any], record_type: str, updates: dict[str, Any],
) -> None:
    schema = _answered_review_payload_schema(record_type)
    for pointer, value in updates.items():
        if not isinstance(pointer, str):
            raise AnsweredReviewExecutionError(
                "answered_review_field_updates_invalid", "field update paths must be strings",
            )
        parent, key, _ = _pointer_target(payload, pointer, allow_missing_leaf=True)
        tokens = [_decode_pointer_token(token) for token in pointer[1:].split("/")]
        node = schema
        for token in tokens:
            if node.get("type") == "array" and token.isascii() and token.isdecimal():
                node = node.get("items") or {}
            else:
                node = (node.get("properties") or {}).get(token) or {}
        if not node:
            raise AnsweredReviewExecutionError(
                "answered_review_json_pointer_missing",
                f"JSON pointer field does not exist in the registered Owner command: {pointer}",
            )
        error = next(Draft202012Validator(node, format_checker=Draft202012Validator.FORMAT_CHECKER)
                     .iter_errors(value), None)
        if error is not None:
            raise AnsweredReviewExecutionError(
                "answered_review_field_value_invalid", f"{pointer}: {error.message}",
            )
        parent[key] = deepcopy(value)
        if record_type == "processing_tasks" and tokens[0] == "tasks" and "entries" in payload:
            canonical = "/entries" + pointer[len("/tasks"):]
            if canonical in updates and updates[canonical] != value:
                raise AnsweredReviewExecutionError(
                    "answered_review_field_updates_invalid", f"同一加工行的两处答复不一致：{pointer}",
                )
            entry, field, _ = _pointer_target(payload, canonical, allow_missing_leaf=True)
            entry[field] = deepcopy(value)


def _registered_review_actions(record_type: str):
    from .agent_host import installed_agent_host

    spec = get_runtime_record_spec(record_type)
    if spec is None or not spec.owner or not spec.owner_record_type:
        return {}
    actions = installed_agent_host().compiler_policy.answered_review_actions
    return actions.get((spec.owner, spec.owner_record_type), {})


def _answered_review_action(record_type: str, resolution: dict[str, Any]):
    actions = _registered_review_actions(record_type)
    raw = resolution.get("business_action")
    legacy = [name for name, action in actions.items()
              if action.legacy_flag and resolution.get(name) is not None]
    if legacy:
        if raw is not None or len(legacy) != 1 or resolution[legacy[0]] is not True:
            raise AnsweredReviewExecutionError(
                "answered_review_business_action_invalid", "请只提交一个已登记的处理动作",
            )
        raw = {"action_id": legacy[0]}
    if raw is None:
        return None
    if (not isinstance(raw, dict) or set(raw) - {"action_id", "arguments"}
            or not isinstance(raw.get("action_id"), str)):
        raise AnsweredReviewExecutionError(
            "answered_review_business_action_invalid", "处理动作必须填写登记名称和参数",
        )
    action_id = raw["action_id"]
    action = actions.get(action_id)
    if action is None:
        raise AnsweredReviewExecutionError(
            "answered_review_business_action_unregistered", f"负责方未登记动作 {action_id}",
        )
    arguments = raw.get("arguments", {})
    if not Draft202012Validator(action.arguments_schema).is_valid(arguments):
        raise AnsweredReviewExecutionError(
            "answered_review_business_action_invalid", f"负责方动作 {action_id} 的参数不正确",
        )
    return action_id, action, arguments


def _materialized_field_from_pointer(pointer: str) -> str:
    if not pointer.startswith("/") or pointer == "/":
        return ""
    parts = [_decode_pointer_token(item) for item in pointer[1:].split("/")]
    if not parts or not parts[0] or parts[0].isdigit():
        return ""
    field = parts[0]
    for part in parts[1:]:
        if not part:
            return ""
        field += f"[{int(part)}]" if part.isdigit() else f".{part}"
    return field


def _answered_review_fields(
    payload: dict[str, Any], pointers: dict[str, Any], fields: set[str],
    *, record_type: str | None = None,
) -> set[str]:
    """A wildcard risk requires explicit answers for every existing array item."""
    answered = {_materialized_field_from_pointer(pointer) for pointer in pointers}

    def expand(current: Any, parts: list[str], prefix: str = "") -> set[str]:
        if not parts:
            return {prefix}
        match = REVIEW_FIELD_SEGMENT_RE.fullmatch(parts[0])
        if match is None or not isinstance(current, dict):
            return set()
        name, index = match.group("name"), match.group("index")
        if name not in current:
            return set()
        path = f"{prefix}.{name}" if prefix else name
        value = current[name]
        if index is None:
            return expand(value, parts[1:], path)
        if not isinstance(value, list) or not value:
            return set()
        indices = range(len(value)) if index == "" else [int(index)]
        result: set[str] = set()
        for item_index in indices:
            if item_index >= len(value):
                return set()
            children = expand(value[item_index], parts[1:], f"{path}[{item_index}]")
            if not children:
                return set()
            result.update(children)
        return result

    spec = get_runtime_record_spec(record_type) if record_type else None
    registered_paths = fact_leaf_paths(spec.facts_schema) if spec is not None else ()
    for field in fields:
        target = field
        if (
            spec is not None and REVIEW_FIELD_SEGMENT_RE.fullmatch(field)
            and "." not in field and "[" not in field
            and field not in payload
            and field not in (spec.facts_schema.get("properties") or {})
            and field not in spec.answerable_relation_fields
        ):
            # Historical Owners emitted a bare leaf name. The registered
            # schema must name exactly one template, and every actual slot
            # must be explicitly answered; never infer a row from the edit.
            templates = [path for path in registered_paths if path.rsplit(".", 1)[-1] == field]
            if len(templates) == 1:
                target = templates[0]
                required = expand(payload, target.split("."))
                if required and required <= answered:
                    answered.add(field)
            continue
        if "[]" in target:
            required = expand(payload, target.split("."))
            if required and required <= answered:
                answered.add(field)
        elif any(
            item.startswith(f"{field}[") or item.startswith(f"{field}.")
            for item in answered
        ):
            # A container risk ("entries") names the whole detail list; one
            # answered child edit ("entries[2].furnace_nos") resolves it, and
            # the Owner preview on apply stays the gate for what remains.
            answered.add(field)
    return answered


def _owner_inapplicable_review_fields(
    *, review_payload: dict[str, Any], owner_payload: dict[str, Any], record_type: str,
    owner_preview=None,
) -> set[str]:
    """Adapt only known relation risks to the existing typed Owner normalizer.

    Retain every other risk and its evidence. One field stops blocking only
    when the Owner explicitly removes all its risks; an absent contribution
    retains the original gate.
    """
    hook = vars(compiler_policy().semantic).get(
        "_procurement_payment_uncertainties_without_purchase_relation_questions"
    )
    risks = review_payload.get("risks") or []
    if any(not isinstance(risk, dict) or not normalize_materialized_field_path(risk.get("field"))
           for risk in risks):
        return set()  # No lossless field mapping: preserve every original gate.
    relation_rows = tuple(
        {"field": normalize_materialized_field_path(risk.get("field")),
         "kind": "relation_ambiguous", "review_risk_index": index}
        for index, risk in enumerate(risks)
        if isinstance(risk, dict) and risk.get("code") in {
            "master_data_ambiguous", "formal_relation_ambiguous"
        } and normalize_materialized_field_path(risk.get("field"))
    )
    if not relation_rows:
        return set()
    candidate = MaterializedSemanticCandidate(
        candidate_ref=str(review_payload.get("decision_id") or ""), record_type=record_type,
        business_purpose="", source_refs=tuple(review_payload.get("source_refs") or ()),
        facts=deepcopy(owner_payload), field_evidence=(), context_trace_refs=(),
        uncertainties=relation_rows,
    )
    retained = (hook(candidate=candidate, payload=owner_payload)
                if callable(hook) else relation_rows)
    if owner_preview is not None and isinstance(owner_preview.preview_result, dict):
        # Only a complete formal Owner preview can retire an obsolete relation
        # question. Normalization failures never reach its writer simulation.
        current_fields = {normalize_materialized_field_path(risk.get("field"))
                          for risk in owner_preview.risks}
        retained = tuple(row for row in retained if row["field"] in current_fields)
    if any(row not in relation_rows for row in retained):
        return set()  # A changed/unknown mapping cannot remove a Review risk.
    removed_indices = {row["review_risk_index"] for row in relation_rows if row not in retained}
    fields = {row["field"] for row in relation_rows if row["review_risk_index"] in removed_indices}
    return {
        field for field in fields
        if all(index in removed_indices for index, risk in enumerate(risks)
               if isinstance(risk, dict) and normalize_materialized_field_path(risk.get("field")) == field)
    }


async def _persist_partial_review_field_resolution(
    db: AsyncSession,
    *,
    review: WechatReview,
    message: SourceMessage,
    review_payload: dict[str, Any],
    owner_payload: dict[str, Any],
    answered_paths: set[str],
) -> tuple[list[dict[str, Any]], list[str]]:
    """Keep confirmed fields in the Review without approving other risks."""

    remaining_risks = [
        deepcopy(item)
        for item in review_payload.get("risks") or []
        if isinstance(item, dict)
        and str(item.get("field") or "").strip() not in answered_paths
    ]
    remaining_fields = [
        str(item).strip()
        for item in review_payload.get("minimum_edit_fields") or []
        if str(item).strip()
        and str(item).strip() not in answered_paths
    ]
    editable = review_payload.get("editable_owner_command")
    if not isinstance(editable, dict):
        raise AnsweredReviewExecutionError(
            "answered_review_owner_payload_missing",
            "Review has no editable Owner command",
        )
    if (editable.get("payload") == owner_payload
            and review_payload.get("risks") == remaining_risks
            and review_payload.get("minimum_edit_fields") == remaining_fields
            and _json_object(review.suggested_data_json,
                             code="answered_review_payload_invalid") == review_payload):
        return remaining_risks, remaining_fields
    editable["payload"] = deepcopy(owner_payload)
    review_payload["risks"] = remaining_risks
    review_payload["minimum_edit_fields"] = remaining_fields
    if isinstance(review_payload.get("parent_proposed_payload"), dict):
        review_payload["parent_proposed_payload"] = deepcopy(owner_payload)
    serialized = json.dumps(
        review_payload,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    )
    review.suggested_data_json = serialized
    review.review_status = "pending"
    await save_review(review)
    await save_parse_state(
        message,
        "pending_review",
        parsed_type=str(review.suggested_type or "") or None,
        parsed_data_json=serialized,
        parse_confidence=None,
    )
    return remaining_risks, remaining_fields


def _seed_registered_missing_master_binding(
    *,
    owner_payload: dict[str, Any],
    pointer: str,
    review_payload: dict[str, Any],
    domain: str,
    canonical_name: str,
    record_type: str,
    reclassifying: bool,
) -> bool:
    """Restore one omitted identifier owned by a master-data Review.

    Semantic candidates contain source names but server-owned identifiers are
    added only after formal master-data resolution. A pending Review may
    therefore omit the exact identifier that its answered master-data action
    must bind. Seed only the registered name-to-identifier pair named by the
    Review risk. When an answered Review corrects the top-level type, the old
    Review cannot name the target Owner's identifier; allow only the target
    Registry's matching source-name field in that reclassification case.
    Arbitrary missing pointers remain rejected.
    """

    if not pointer.startswith("/") or pointer == "/":
        return False
    tokens = [_decode_pointer_token(item) for item in pointer[1:].split("/")]
    if not tokens or any(not token for token in tokens):
        return False
    identifier_field = tokens[-1]
    container: Any = owner_payload
    for token in tokens[:-1]:
        if isinstance(container, dict):
            if token not in container:
                return False
            container = container[token]
            continue
        if isinstance(container, list):
            if not token.isdigit() or int(token) >= len(container):
                return False
            container = container[int(token)]
            continue
        return False
    if not isinstance(container, dict) or identifier_field in container:
        return False
    source_name_fields = MASTER_ID_FIELD_NAME_FIELDS.get(
        (domain, identifier_field)
    )
    if not source_name_fields:
        return False
    minimum_edit_fields = {
        normalize_materialized_field_path(item)
        for item in review_payload.get("minimum_edit_fields") or []
    }
    risk_fields = {
        normalize_materialized_field_path(item.get("field"))
        for item in review_payload.get("risks") or []
        if isinstance(item, dict)
    }
    matching_source_fields = [
        field
        for field in source_name_fields
        if str(container.get(field) or "").strip() == canonical_name
    ]
    if len(matching_source_fields) != 1:
        return False
    source_field = matching_source_fields[0]
    source_pointer = "/" + "/".join([*tokens[:-1], source_field])
    source_field_path = _materialized_field_from_pointer(source_pointer)
    review_owns_binding = (
        normalize_materialized_field_path(source_field_path) in minimum_edit_fields
        and normalize_materialized_field_path(source_field_path) in risk_fields
    )
    continues_reclassification = bool(
        review_payload.get("parent_decision_id")
    ) and isinstance(review_payload.get("parent_proposed_payload"), dict)
    target_owns_binding = (
        reclassifying or continues_reclassification
    ) and is_owner_answerable_review_field(
        record_type=record_type,
        owner_payload=owner_payload,
        field_path=source_field_path,
    )
    if not review_owns_binding and not target_owns_binding:
        return False
    container[identifier_field] = None
    return True


def _payload_matches_field_updates(
    payload: dict[str, Any], field_updates: dict[str, Any]
) -> bool:
    for pointer, expected in field_updates.items():
        try:
            _, _, current = _pointer_target(payload, pointer)
        except AnsweredReviewExecutionError:
            return False
        if current != expected:
            return False
    return True


def _payload_contains_exact_text(payload: Any, expected: str) -> bool:
    if isinstance(payload, str):
        return payload.strip() == expected
    if isinstance(payload, dict):
        return any(_payload_contains_exact_text(item, expected) for item in payload.values())
    if isinstance(payload, list):
        return any(_payload_contains_exact_text(item, expected) for item in payload)
    return False


OWNER_WORDS_ANSWER_PREFIX = "owner-words:"
SOURCE_EVIDENCE_ANSWER_PREFIX = "source-evidence:"


async def answer_case_event_keys(db: AsyncSession, event_key: str) -> list[str]:
    """一件事的所有答复口：同一来源消息、同一类单据的历次待审是同一件事。

    重读一次就开一张新待审（8407→8414→8441），所有者的原话记在当时那张上；
    认原话时把这件事此前各张待审上的一起认，不要求所有者在新单上再答一遍。
    """

    key = str(event_key)
    _, _, raw = key.partition("wechat-review:")
    if not key.startswith("wechat-review:") or not raw.isdigit():
        return [key]
    review = await get_wechat_review(int(raw))
    record_type = str(getattr(review, "suggested_type", None) or "")
    if review is None or not record_type:
        return [key]
    ids = [row.id for row in await list_reviews(
        "wechat", source_ids=[review.wechat_message_id], id_at_most=review.id, any_types=[record_type],
    )] if review.wechat_message_id is not None else []
    return [f"wechat-review:{int(value)}" for value in ids] or [key]


def _experience_actor(answer_authority: dict[str, Any] | None, actor: str) -> str:
    """纠错经验上记“谁确认的”。

    为什么（所有者 12-06 问“助手为啥啥经验都记不住”）：经验当真值的门槛只认人
    （user:/review:/management: 开头）。值班台替所有者执行时 actor 记的是 ``ai-duty-desk:<答复号>``，
    所有者经 Agent 转交时是 ``owner_via_agent:<Agent>``，门槛认不出是人，所有者亲口定过、
    回读也核过的纠正全被降成“只留记录”（12-06 正式站查到 180 件 authenticated_actor_missing）。
    这里只把已核实的所有者授权认成人：原话（owner_words，上面已核对是这件事下所有者的原话、原文一致）
    和待办处理（owner_work_item_action，转交已由 relay_attribution 核过是所有者原话）。
    值班台自己重看来源（source_evidence）是 AI 的判断，不是人确认，照旧只留记录。门槛本身不改。
    """
    kind = (answer_authority or {}).get("authority")
    if kind == "owner_words":
        return f"review:owner-words:{answer_authority['feedback_id']}"[:120]
    if kind == "owner_work_item_action" and actor.startswith("owner_via_agent:"):
        return f"review:{actor}"[:120]
    return actor


async def _verify_answer_authority(
    db: AsyncSession,
    *,
    event_key: str,
    answer_id: str,
    answer_text: str,
) -> dict[str, Any]:
    if answer_id.startswith(OWNER_WORDS_ANSWER_PREFIX):
        # 新值班：所有者的原话（那件事待办下的“所有者”评论；11-26 以前是小库里那一条）就是授权，不要求旧题目轮次和选项。
        raw = answer_id[len(OWNER_WORDS_ANSWER_PREFIX):]
        from backend.architecture.profile_registry import get_runtime_registry

        read = get_runtime_registry().resolve_capability(
            "attention.ai_patrol.platform.message_operations", "lookup_owner_words",
        )
        row = await read(db, raw) if raw else None
        case = ":".join(event_key.split(":")[:2])
        # 记在同一件事（同一批消息的值班台待办）上的话，对这件事的每张待审都算数（#3902：所有者的回话记在事件上）。
        if (row is None or (row["event_key"] not in await answer_case_event_keys(db, case)
                            and case not in (row.get("event_keys") or ()))
                or str(row["text"]).strip() != answer_text):
            raise AnsweredReviewExecutionError(
                "answered_review_answer_authority_missing",
                "owner-words answer_id must name the owner's recorded words for this case "
                "(this review or an earlier review of the same source and record type), with the exact text",
            )
        return {"authority": "owner_words", "feedback_id": row["id"], "answer_id": answer_id, "at": row.get("at")}
    if answer_id.startswith(SOURCE_EVIDENCE_ANSWER_PREFIX):
        # 值班台自己重看的来源消息就是依据（answer_text 写它核对出的那句结论），与统一更正入口同一规矩：
        # 只核对来源消息真实存在；数值对不对得上仍由负责方预览、入账、回读把关。
        raw = answer_id[len(SOURCE_EVIDENCE_ANSWER_PREFIX):].split(",")
        ids = sorted({int(value) for value in raw if value.strip().isdigit()})
        found = set(await load_source_messages(db, ids)) if ids else set()
        if not ids or len(ids) != len(raw) or found != set(ids):
            raise AnsweredReviewExecutionError(
                "answered_review_answer_authority_missing",
                f"source-evidence answer_id must name existing source messages; missing: {sorted(set(ids) - found)}",
            )
        return {"authority": "source_evidence", "message_ids": ids, "answer_id": answer_id}
    raise AnsweredReviewExecutionError(
        "answered_review_answer_authority_missing",
        "answer_id must be owner-words:<id> (the owner's recorded words) or "
        "source-evidence:<message ids> (source messages the duty desk re-read itself)",
    )


async def _existing_answered_party(
    db: AsyncSession, *, canonical_name: str
) -> Any:
    """Find the one formal party an answered name already identifies.

    ``canonical_name`` is unique, so an exact row (even inactive) wins.
    Otherwise the unified resolver decides: a legal name, alias, identifier or
    unique typing-slip near name of an existing party reuses that party, so a
    real company never gets a second row; several candidates stay a question.
    The party's standard fields come from the generic master-data read.
    """

    if not canonical_name:
        return None
    read_party = get_runtime_registry().resolve_capability("master-data.identity", "read_party")
    existing = await read_party(db, canonical_name=canonical_name)
    if existing is not None:
        return existing
    resolution = await compiler_policy().context_data.resolve_master_data(
        db, "party", canonical_name
    )
    if resolution.status == "ambiguous":
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_ambiguous",
            f"answered party name matches several formal parties: {canonical_name}",
        )
    if resolution.entity_id is None:
        return None
    return await read_party(db, party_id=int(resolution.entity_id))


def _answered_master_data_source_names(
    *, domain: str, canonical_name: str, existing: Any
) -> list[str]:
    """Names that may evidence this resolution inside the Review payload."""

    names = [canonical_name]
    if domain == "party" and existing is not None:
        names.extend(
            [
                str(getattr(existing, "canonical_name", "") or ""),
                str(getattr(existing, "legal_name", "") or ""),
            ]
        )
    return [name for name in dict.fromkeys(names) if name]


async def _stage_or_reuse_master_data(
    db: AsyncSession,
    *,
    domain: str,
    canonical_name: str,
    attributes: dict[str, Any],
    actor: str,
    existing: Any = None,
) -> tuple[Any, bool, list[str]]:
    if domain != "party":
        entity, _ = await compiler_policy().services.stage_master_data_entity(
            db,
            domain=domain,
            canonical_name=canonical_name,
            attributes=attributes,
        )
        return entity, False, []

    requested_roles = list(
        dict.fromkeys(
            str(item).strip()
            for item in (attributes.get("roles") or ["customer"])
            if str(item).strip()
        )
    )
    if existing is None:
        entity, _ = await compiler_policy().services.stage_master_data_entity(
            db,
            domain=domain,
            canonical_name=canonical_name,
            attributes={**attributes, "roles": requested_roles},
        )
        return entity, False, requested_roles
    if existing.status != "active":
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_inactive",
            f"formal party is not active: {canonical_name}",
        )
    added_roles = [
        role
        for role in requested_roles
        if await compiler_policy().services.ensure_party_role(
            db,
            party_id=int(existing.id),
            role_key=role,
            reason=(
                "answered review reused the formal party and recorded its "
                "bounded business role"
            ),
            actor=actor,
        )
    ]
    return existing, True, added_roles


def _validate_master_data_binding(
    *, domain: str, canonical_name: str, bind_path: str, current_value: Any
) -> None:
    suffixes = _IDENTIFIER_FIELD_SUFFIXES.get(domain)
    if suffixes is None:
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_domain_invalid",
            f"unsupported master-data domain: {domain}",
        )
    field_name = bind_path.rsplit("/", 1)[-1]
    if not any(field_name == suffix or field_name.endswith(suffix) for suffix in suffixes):
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_binding_invalid",
            f"master-data binding does not target a {domain} identifier: {bind_path}",
        )
    if current_value not in (None, ""):
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_already_bound",
            f"master-data identifier is already populated: {bind_path}",
        )
    if not canonical_name:
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_name_missing",
            "canonical_name is required",
        )


def _party_roles_for_bind_paths(
    *, bind_paths: list[str], attributes: dict[str, Any]
) -> list[str]:
    inferred = list(
        dict.fromkeys(
            role
            for path in bind_paths
            for token, role in PARTY_ROLE_BY_FIELD_TOKEN.items()
            if token in path.rsplit("/", 1)[-1].casefold()
        )
    )
    if not inferred:
        raise AnsweredReviewExecutionError(
            "answered_review_party_role_ambiguous",
            "party identifier path does not identify a bounded business role",
        )
    requested = list(
        dict.fromkeys(
            str(item).strip().casefold()
            for item in (attributes.get("roles") or inferred)
            if str(item).strip()
        )
    )
    if set(requested) != set(inferred):
        raise AnsweredReviewExecutionError(
            "answered_review_party_role_mismatch",
            "party roles must match the customer/supplier/processor identifier paths",
        )
    return inferred



async def _answered_customer_policy(db, *, resolution, payload, record_type, event_key,
                                    answer_id, answer_text, actor, dry_run=False):
    policy = resolution.get("customer_sales_policy")
    if policy is None:
        return None
    raise AnsweredReviewExecutionError("answered_review_customer_policy_invalid",
                                       "unsupported customer policy resolution")


async def _new_review_risk_fields(
    db: AsyncSession, *, review_payload: dict[str, Any], answered_paths: set[str], answer_id: str, event_key: str,
) -> set[str]:
    """An answer to an old unknown slot cannot clear a new independent risk."""
    from .business_agent_decision_v2_service import decision_row_payload
    from .business_agent_review_v2_service import _same_review_question_fields, normalize_unreadable_review_risk_pair, owner_review_risk_equivalent
    from .read_decision_store import get_decision

    if not any((risk.get("audit") or {}).get("owner_preview_hash")
               and risk.get("field") in answered_paths for risk in review_payload.get("risks") or []):
        return set()
    decision = await get_decision(review_payload.get("decision_id"))
    original = decision_row_payload(decision) if decision else {}
    risks = original.get("business_risks")
    command = original.get("owner_command")
    if not isinstance(risks, list) or not isinstance(command, dict):
        return set()
    from .business_agent_review_experience_event_service import load_source_cluster_experience_manifest
    hashes, version, manifest = {}, None, None
    if decision and any((r.get("audit") or {}).get("visual_field_sources") for r in review_payload.get("risks") or []):
        hashes, version, manifest = await load_source_cluster_experience_manifest(
            db, agent_name=decision.agent_name, decision_id=decision.decision_id,
            source_refs=tuple(command.get("source_refs") or []))
    spec = get_runtime_record_spec(str(review_payload.get("record_type") or ""))
    new_fields = set()
    for current in review_payload.get("risks") or []:
        field = str(current.get("field") or "")
        audit = current.get("audit") or {}
        if field not in answered_paths or not audit.get("owner_preview_hash"):
            continue
        equivalents = []
        for risk in risks:
            original_risk, compared_risk = normalize_unreadable_review_risk_pair(risk, current, command, hashes, version, manifest)
            old = {"record_type": review_payload.get("record_type"),
                   "editable_owner_command": command, "risks": [original_risk],
                   "minimum_edit_fields": [risk.get("field")]}
            new = {**review_payload, "risks": [compared_risk], "minimum_edit_fields": [field]}
            if ((risk.get("formal_context_summary") == (current.get("audit") or {}).get("formal_context_summary")
                    and _same_review_question_fields(old, new))
                    or owner_review_risk_equivalent(spec=spec, old=risk, new=current, command=command,
                                                  hashes=hashes, version=version)):
                equivalents.append(risk)
        if len(equivalents) != 1:
            new_fields.add(field)
    return new_fields


async def _bind_answered_master_data(
    db: AsyncSession, *, master_data_resolutions, owner_payload, review_payload,
    record_type, reclassifying, actor,
) -> list[dict[str, Any]]:
    """所有者答复里的主数据：选定已有对象或建新对象（往来方可补角色），编号绑到登记的编号字段。

    执行和预览共用这一段；预览时调用方在保存点里调、做完回滚。"""

    master_data_readback: list[dict[str, Any]] = []
    for raw_resolution in master_data_resolutions:
        if not isinstance(raw_resolution, dict):
            raise AnsweredReviewExecutionError(
                "answered_review_master_data_invalid",
                "each master-data resolution must be an object",
            )
        domain = str(raw_resolution.get("domain") or "").strip().casefold()
        canonical_name = str(raw_resolution.get("canonical_name") or "").strip()
        attributes = raw_resolution.get("attributes") or {}
        bind_paths = raw_resolution.get("bind_paths") or []
        if not isinstance(attributes, dict):
            raise AnsweredReviewExecutionError(
                "answered_review_master_data_invalid",
                "master-data attributes must be an object",
            )
        if (
            not isinstance(bind_paths, list)
            or not bind_paths
            or len(bind_paths) > 20
            or not all(isinstance(item, str) for item in bind_paths)
        ):
            raise AnsweredReviewExecutionError(
                "answered_review_master_data_binding_invalid",
                "bind_paths must contain 1..20 JSON pointers",
            )
        formal = MODEL_FORMAL_REF_RE.fullmatch(str(raw_resolution.get("formal_ref") or "").strip())
        if formal is not None:
            # 选定已有正式对象（领域:编号）：不比名称、不新建，编号落到同一行登记的编号字段；
            # 对象在不在用、角色对不对由负责方按编号核对。
            for pointer in bind_paths:
                parent_pointer, _, field = pointer.rpartition("/")
                container = _pointer_target(owner_payload, parent_pointer)[2] if parent_pointer else owner_payload
                names = MASTER_ID_FIELD_NAME_FIELDS.get((formal["domain"], field)) or ()
                if not isinstance(container, dict) or not any(container.get(name) for name in names):
                    raise AnsweredReviewExecutionError(
                        "answered_review_master_data_binding_invalid",
                        f"{pointer} is not the registered {formal['domain']} identifier of a named row",
                    )
                container[field] = int(formal["id"])
            master_data_readback.append({"canonical_ref": formal.group(0), "domain": formal["domain"],
                                         "entity_id": int(formal["id"]), "reused": True, "bind_paths": bind_paths})
            continue
        existing_party = (
            await _existing_answered_party(db, canonical_name=canonical_name)
            if domain == "party"
            else None
        )
        if not any(
            _payload_contains_exact_text(owner_payload, name)
            for name in _answered_master_data_source_names(
                domain=domain,
                canonical_name=canonical_name,
                existing=existing_party,
            )
        ):
            raise AnsweredReviewExecutionError(
                "answered_review_master_data_not_in_source",
                "canonical master-data name is not present in the Review payload",
            )
        if domain == "party":
            attributes = {
                **attributes,
                "roles": _party_roles_for_bind_paths(
                    bind_paths=bind_paths,
                    attributes=attributes,
                ),
            }
        targets = []
        for pointer in bind_paths:
            try:
                parent, key, current_value = _pointer_target(
                    owner_payload, pointer
                )
            except AnsweredReviewExecutionError as exc:
                if exc.code != "answered_review_json_pointer_missing" or not (
                    _seed_registered_missing_master_binding(
                        owner_payload=owner_payload,
                        pointer=pointer,
                        review_payload=review_payload,
                        domain=domain,
                        canonical_name=canonical_name,
                        record_type=record_type,
                        reclassifying=reclassifying,
                    )
                ):
                    raise
                parent, key, current_value = _pointer_target(
                    owner_payload, pointer
                )
            _validate_master_data_binding(
                domain=domain,
                canonical_name=canonical_name,
                bind_path=pointer,
                current_value=current_value,
            )
            targets.append((pointer, parent, key))
        try:
            entity, reused, added_roles = await _stage_or_reuse_master_data(
                db,
                domain=domain,
                canonical_name=canonical_name,
                attributes=attributes,
                actor=actor,
                existing=existing_party,
            )
        except (IntegrityError, ValueError) as exc:
            raise AnsweredReviewExecutionError(
                "answered_review_master_data_rejected",
                str(exc),
            ) from exc
        for _, parent, key in targets:
            parent[key] = int(entity.id)
        master_data_readback.append(
            {
                "canonical_ref": f"{domain}:{int(entity.id)}",
                "domain": domain,
                "canonical_name": canonical_name,
                "entity_id": int(entity.id),
                "reused": reused,
                "added_roles": added_roles,
                "bind_paths": bind_paths,
            }
        )
    return master_data_readback


async def execute_answered_wechat_review(
    db: AsyncSession,
    *,
    event_key: str,
    review_id: int,
    source_message_id: int,
    answer_id: str,
    answer_text: str,
    resolution: dict[str, Any],
    owner_action: dict[str, Any] | None = None,
    preview_only: bool = False,
    operation: AnsweredReviewOperation | None = None,
) -> dict[str, Any]:
    """Apply one exact answered Review through existing formal owners.

    The caller supplies registered Owner fields, a registered action, or
    optional master-data drafts. New master-data rows and the Review owner
    action stay in one transaction, so a blocked Owner result leaves neither.

    ``owner_action`` is the other answer authority: the owner chose on the
    work-item card while signed in (``actor``) against an exact preview
    (``preview_hash``), so no duty-desk question round is needed.  Everything
    after the authority check is the same executor.
    """

    if review_id <= 0 or source_message_id < 0:
        raise AnsweredReviewExecutionError(
            "answered_review_identity_invalid",
            "review_id must be positive; source_message_id is optional",
        )
    if event_key != f"wechat-review:{review_id}":
        raise AnsweredReviewExecutionError(
            "answered_review_event_mismatch",
            "event_key does not match review_id",
        )
    normalized_answer_id = str(answer_id or "").strip()
    normalized_answer = str(answer_text or "").strip()
    if (not preview_only and not normalized_answer_id) or len(normalized_answer_id) > 160:
        raise AnsweredReviewExecutionError(
            "answered_review_answer_id_invalid",
            "answer_id is required and must be at most 160 characters",
        )
    if (not preview_only and not normalized_answer) or len(normalized_answer) > 4000:
        raise AnsweredReviewExecutionError(
            "answered_review_answer_invalid",
            "answer_text is required and must be at most 4000 characters",
        )
    if not isinstance(resolution, dict):
        raise AnsweredReviewExecutionError(
            "answered_review_resolution_invalid",
            "resolution must be an object",
        )
    if preview_only:
        answer_authority = None
    elif owner_action is not None:
        owner_actor = str(owner_action.get("actor") or "").strip()
        preview_hash = str(owner_action.get("preview_hash") or "").strip()
        if not owner_actor or not preview_hash:
            raise AnsweredReviewExecutionError(
                "answered_review_owner_action_invalid",
                "owner work-item action requires the signed-in actor and its preview hash",
            )
        answer_authority = {
            "authority": "owner_work_item_action",
            "answer_id": normalized_answer_id,
            "actor": owner_actor,
            "preview_hash": preview_hash,
        }
    else:
        answer_authority = await _verify_answer_authority(
            db,
            event_key=event_key,
            answer_id=normalized_answer_id,
            answer_text=normalized_answer,
        )

    review = await get_wechat_review(review_id)
    if review is None:
        raise AnsweredReviewExecutionError(
            "answered_review_not_found",
            f"Review not found: {review_id}",
        )
    # 来源消息号可不传：待审单自己的来源就是它；传了必须一致。
    source_message_id = source_message_id or int(review.wechat_message_id)
    if int(review.wechat_message_id) != source_message_id:
        raise AnsweredReviewExecutionError(
            "answered_review_source_mismatch",
            "source_message_id does not match the Review",
        )
    message = await load_source_message(db, source_message_id)
    if message is None:
        raise AnsweredReviewExecutionError(
            "answered_review_source_not_found",
            f"source message not found: {source_message_id}",
        )
    actor = (str(owner_action["actor"]).strip() if owner_action is not None
             else f"ai-duty-desk:{normalized_answer_id}")[:120]
    requested_action = _answered_review_action(
        str(resolution.get("record_type") or review.suggested_type or review.final_type or ""), resolution,
    )
    if preview_only and review.review_status != "pending":
        raise AnsweredReviewExecutionError(
            "answered_review_not_pending", f"Review is not editable: {review.review_status}",
        )
    completed_result = None
    if operation is not None and not preview_only:
        await operation.bind(review, normalized_answer_id, normalized_answer, source_message_id, resolution)
        state = operation.state
        if state["phase"] == "complete":
            completed_result = state["result"]
            if review.review_status == "pending":
                raise AnsweredReviewExecutionError("answered_review_formal_readback_mismatch",
                                                   "答复已有完成回执，但待审仍为待办，请核对原单")
        elif operation.retry and state["phase"] not in {"prepared", "partial"}:
            pending = {
                "schema_version": "answered_review_execution.v1", "status": "recovery_needs_review",
                "event_key": event_key, "review_id": review_id, "source_message_id": source_message_id,
                "answer_id": normalized_answer_id, "recovery_phase": state["phase"],
                "formal_readback_verified": False, "transaction_committed": False,
                "reason": "请按原来源核对已执行的步骤和正式单据，再继续结案。",
            }
            # 原执行被中断：负责方还没开始写（没有原决定），或按原决定只读核实账上确实没写，就从头再办；
            # 已写进账的按原决定回读结案；认不清的保留原凭据，由值班台按来源核对。
            written = await answered_owner_written(db, receipt=state) if state.get("decision_id") else False
            if written is False:
                await operation.restart()
                db.info["answered_review_operation"] = operation
            else:
                recovered = (await recover_answered_owner(db, receipt=state, review=review, message=message,
                                                          reviewer=actor) if written else None)
                if recovered is None:
                    return pending
                return await _finish_answered_owner(
                    db, result=recovered, review=review, message=message, resolution=resolution, event_key=event_key,
                    normalized_answer_id=normalized_answer_id, normalized_answer=normalized_answer,
                    answer_authority=answer_authority, actor=actor, **state["completion"],
                )
        else:
            db.info["answered_review_operation"] = operation
    if review.review_status != "pending":
        if review.review_status in {"approved", "modified"}:
            if operation is not None and completed_result is None:
                await operation.record(phase="checking_terminal_review")
            same_answer = str(review.reviewer or "") == actor
            requested_field_updates = resolution.get("field_updates") or {}
            terminal_fields_match = False
            if (
                same_answer
                and isinstance(requested_field_updates, dict)
                and requested_field_updates
            ):
                terminal_payload = _json_object(
                    review.final_data_json,
                    code="answered_review_final_payload_invalid",
                )
                terminal_fields_match = _payload_matches_field_updates(
                    terminal_payload,
                    requested_field_updates,
                )
            if resolution.get("customer_sales_policy") is not None and not same_answer:
                raise AnsweredReviewExecutionError("answered_review_not_pending",
                                                   "customer policy requires the original applied answer")
            if completed_result is not None and same_answer and requested_field_updates and not terminal_fields_match:
                raise AnsweredReviewExecutionError("answered_review_formal_readback_mismatch",
                                                   "待审终态字段与已完成答复不一致，请核对原单")
            if same_answer and (terminal_fields_match or not requested_field_updates):
                terminal_payload = _json_object(review.final_data_json,
                                                code="answered_review_final_payload_invalid")
                if str(review.final_type or "") == "sales_batch" and any(
                    isinstance(entry, dict) and entry.get("pricing_input_unit_price") is not None
                    for entry in terminal_payload.get("entries") or []
                ):
                    pricing_readback = await compiler_policy().owner.readback_sales_batch_pricing(
                        db, payload=terminal_payload, message=message, owner_result={}, repreview_result={},
                    )
                    if not pricing_readback.get("verified"):
                        raise AnsweredReviewExecutionError("answered_review_formal_readback_mismatch",
                                                           json.dumps(pricing_readback, ensure_ascii=False))
                customer_policy = await _answered_customer_policy(
                    db, resolution=resolution, payload=terminal_payload,
                    record_type=str(review.final_type or ""), event_key=event_key,
                    answer_id=normalized_answer_id, answer_text=normalized_answer, actor=actor,
                    dry_run=completed_result is not None,
                )
                if completed_result is not None:
                    return {**completed_result, "status": "already_applied", "transaction_committed": False}
            else:
                customer_policy = None
            if (
                not same_answer
                or not isinstance(requested_field_updates, dict)
                or not requested_field_updates
                or terminal_fields_match
            ):
                return {
                    "schema_version": "answered_review_execution.v1",
                    "status": (
                        "applied" if customer_policy and customer_policy.get("role_added")
                        else "already_applied" if same_answer else "already_resolved"
                    ),
                    "event_key": event_key,
                    "review_id": review_id,
                    "source_message_id": source_message_id,
                    "review_status": review.review_status,
                    "message_parse_status": message.parse_status,
                    "record_type": review.final_type,
                    "transaction_committed": False,
                    "formal_readback_verified": True,
                    "answer_id": normalized_answer_id,
                    "answer_authority": answer_authority,
                    **({"customer_sales_policy": customer_policy} if customer_policy is not None else {}),
                }
            # A retry of the same verified answer is not complete when the
            # terminal payload disagrees with its exact field update. Re-enter
            # the existing Review/Owner path in this transaction so a fixed
            # compiler can repair the prior faulty projection and business row.
            review.review_status = "pending"
            await save_review(review)
        else:
            raise AnsweredReviewExecutionError(
                "answered_review_not_pending",
                f"Review is not editable: {review.review_status}",
            )

    review_payload = _json_object(
        review.suggested_data_json,
        code="answered_review_payload_invalid",
    )
    if review_payload.get("schema_version") != REVIEW_VERSION:
        raise AnsweredReviewExecutionError(
            "answered_review_contract_required",
            "Review is not a current Business Agent Review",
        )
    owner_command = review_payload.get("editable_owner_command")
    owner_payload = (
        # Stored payloads predate contract-field retirements; strip the retired
        # keys so executing a legacy Review replays its original decision.
        strip_retired_replay_fact_fields(owner_command.get("payload"))
        if isinstance(owner_command, dict)
        and isinstance(owner_command.get("payload"), dict)
        else None
    )
    if owner_payload is None:
        raise AnsweredReviewExecutionError(
            "answered_review_owner_payload_missing",
            "Review has no editable Owner payload",
        )
    expected_record_type = str(
        review_payload.get("record_type") or review.suggested_type or ""
    ).strip()
    # 不传记录类型就按待审单自己的类型（只有改判类型时才需要传）。
    record_type = str(resolution.get("record_type") or expected_record_type).strip()
    spec = get_runtime_record_spec(record_type) if record_type else None
    if spec is None:
        raise AnsweredReviewExecutionError(
            "answered_review_record_type_mismatch",
            f"resolution record_type is not registered: {record_type!r}",
        )
    if preview_only and not resolution:
        return {
            "schema_version": "answered_review_execution.v1", "status": "contract",
            "review_id": review_id, "source_message_id": source_message_id, "record_type": record_type,
            "field_schema": _answered_review_payload_schema(record_type),
            "business_actions": {
                name: action.arguments_schema for name, action in _registered_review_actions(record_type).items()
            },
            "transaction_committed": False,
        }
    # 预览从这里起和执行走同一段：先开保存点，后面凡是要改本库的步骤（确认另一笔、换来源候选、
    # 建主数据）照执行时一样做，交负责方只读预览后整个回滚；外部账本的写入由负责方在预览模式下只算不写。
    preview_savepoint = await db.begin_nested() if preview_only else None
    reclassifying = record_type != expected_record_type
    disposition = str(resolution.get("disposition") or "apply").strip()
    if disposition not in {"apply", "ignore_source"}:
        raise AnsweredReviewExecutionError(
            "answered_review_disposition_invalid",
            "resolution disposition must be apply or ignore_source",
        )
    field_updates = resolution.get("field_updates") or {}
    master_data_resolutions = resolution.get("master_data") or []
    occurrence_decision = resolution.get("occurrence_decision")
    if occurrence_decision is not None:
        risks = review_payload.get("risks") or []
        identity = ((risks[0].get("observed_value") or {}).get("occurrence_identity")
                    if len(risks) == 1 and isinstance(risks[0], dict) else None)
        # 是不是“另一笔”由值班按所有者原话判断；只认单条风险、不改业务身份。
        # 这张单另有疑点时不是办不了：其余疑点先用 field_updates 答掉（会先记下、摘掉答过的），
        # 只剩重复这一条再交本确认。提示里说清顺序，免得被读成此路不通。
        if (occurrence_decision != "distinct" or not isinstance(identity, dict)
                or reclassifying or disposition != "apply" or field_updates or master_data_resolutions
                or resolution.get("customer_sales_policy")):
            raise AnsweredReviewExecutionError("answered_review_occurrence_confirmation_invalid",
                "确认另一笔须在这张单只剩重复这一条疑点时单独提交：其余疑点请先答复，且不得同时修改业务身份")
        review_payload["confirmed_distinct_occurrence"] = {
            "identity": deepcopy(identity), "answer_id": normalized_answer_id, "answer_text": normalized_answer}
        review.suggested_data_json = json.dumps(review_payload, ensure_ascii=False)
        if not preview_only:
            if operation is not None:
                await operation.record(phase="editing_review")
            await save_review(review)
            await db.flush()
    if requested_action is not None and (
        reclassifying or disposition != "apply" or field_updates or master_data_resolutions
        or resolution.get("customer_sales_policy") or occurrence_decision is not None
        or resolution.get("use_current_source_candidate") or resolution.get("confirm_as_is")
        or resolution.get("slice_inventory_stocktake")
    ):
        raise AnsweredReviewExecutionError(
            "answered_review_business_action_conflict", "负责方动作须单独提交",
        )

    if not isinstance(field_updates, dict) or len(field_updates) > 50:
        raise AnsweredReviewExecutionError(
            "answered_review_field_updates_invalid",
            "field_updates must contain at most 50 JSON-pointer values",
        )
    if not isinstance(master_data_resolutions, list) or len(master_data_resolutions) > 10:
        raise AnsweredReviewExecutionError(
            "answered_review_master_data_invalid",
            "master_data must contain at most 10 resolutions",
        )
    if disposition == "ignore_source" and (
        field_updates or master_data_resolutions or resolution.get("customer_sales_policy")
    ):
        raise AnsweredReviewExecutionError(
            "answered_review_ignore_resolution_mixed",
            "ignore_source cannot include field or master-data changes",
        )
    source_candidate = None
    retired_owner_risks = []
    source_selection = resolution.get("use_current_source_candidate", False)
    if not isinstance(source_selection, bool):
        raise AnsweredReviewExecutionError("answered_review_source_selection_invalid", "source selection must be boolean")
    if source_selection:
        if operation is not None:
            await operation.record(phase="editing_review")
        if reclassifying or disposition != "apply":
            raise AnsweredReviewExecutionError("answered_review_source_action_changed", "source re-identification cannot grant a different record type or action")
        from .business_agent_manual_review import _decision_for_review
        from .business_agent_owner import preview_owner_command
        from .business_agent_review_v2_service import retain_answered_review_risks
        try:
            source_candidate, _ = await pending_review_source_correction(
                db, review_payload=review_payload, reviewer=actor, human_field_updates=field_updates,
            )
            from .business_agent_decision_v2_service import decision_row_payload
            from .business_agent_owner_execution import _candidate_from_persisted_decision
            from dataclasses import replace
            original_decision = await _decision_for_review(db, review_payload=review_payload)
            persisted = decision_row_payload(original_decision)
            persisted_evidence = (persisted.get("owner_command") or {}).get("evidence") or {}
            prior_source = (persisted_evidence.get("source_correction") or {}).get("original_authority") or {}
            selected_source = (source_candidate.command.get("evidence", {}).get("source_correction") or {}).get("original_authority") or {}
            binding_keys = ("authority", "source_decision_id", "source_command_hash",
                            "source_identity_hash_version", "source_hashes", "manifest_hash")
            if (original_decision.action == "review"
                    and prior_source.get("authority") == "same_source_persisted_decision"
                    and all(prior_source.get(key) == selected_source.get(key) for key in binding_keys)
                    and (persisted_evidence.get("human_override") or {}).get("actor") == actor
                    and (persisted_evidence.get("answered_review_resolution") or {}).get("field_updates") == field_updates):
                # The first attempt's immutable Decision keeps this answer's
                # source lineage. A mutable latest Review is not new authority.
                previous = _candidate_from_persisted_decision(original_decision)
                previous = replace(previous, business_risks=source_candidate.business_risks)
                readback = await preview_owner_command(db, candidate=previous)
                prior_preview = persisted.get("owner_preview") or {}
                if (readback.status == "blocked" and isinstance(readback.preview_result, dict)
                        and readback.preview_token == prior_preview.get("preview_token")):
                    if preview_savepoint is not None:
                        await preview_savepoint.rollback()
                    return {
                        "schema_version": "answered_review_execution.v1", "status": "partial_resolution_recorded",
                        "event_key": event_key, "review_id": review_id, "source_message_id": source_message_id,
                        "answer_id": normalized_answer_id, "answer_authority": answer_authority,
                        "confirmed_field_updates": deepcopy(field_updates),
                        "risks": deepcopy(review_payload.get("risks") or []),
                        "remaining_edit_fields": list(review_payload.get("minimum_edit_fields") or []),
                        "review_draft_persisted": False, "formal_readback_verified": False,
                        "transaction_committed": False, "master_data_changes_rolled_back": False,
                    }
                if readback.status in {"ready", "duplicate"} and isinstance(readback.preview_result, dict):
                    from .business_agent_owner import OwnerPreviewV1
                    from .business_agent_review_v2_service import build_business_agent_review_v2
                    from .record_contract import SOURCE_RISKS
                    # Retire only the exact risks contributed by this answer's
                    # first real Owner preview. Source and other unanswered
                    # risks remain constraints even when inventory recovers.
                    first_preview = OwnerPreviewV1(**prior_preview)
                    first_owner_risks = tuple(risk for risk in first_preview.risks
                                              if risk.get("code") not in SOURCE_RISKS)
                    if first_owner_risks and isinstance(first_preview.preview_result, dict):
                        retired_owner_risks = build_business_agent_review_v2(
                            decision=original_decision, candidate=previous,
                            preview=replace(first_preview, risks=first_owner_risks),
                        )["risks"]
            source_preview = await preview_owner_command(db, candidate=source_candidate)
            from .record_contract import SOURCE_RISKS
            source_preview = replace(source_preview, risks=tuple(
                risk for risk in source_preview.risks if risk.get("code") in SOURCE_RISKS))
            original_decision = await _decision_for_review(db, review_payload=review_payload)
            review_payload = await retain_answered_review_risks(
                db, row=review, decision=original_decision, candidate=source_candidate,
                preview=source_preview, answer_id=normalized_answer_id,
            )
            if retired_owner_risks:
                retired = [risk for risk in review_payload.get("risks") or []
                           if risk in retired_owner_risks]
                remaining = [risk for risk in review_payload.get("risks") or []
                             if risk not in retired_owner_risks]
                if retired:
                    review_payload["owner_inapplicable_review_risks"] = deepcopy(retired)
                    review_payload["risks"] = remaining
                    remaining_fields = {risk.get("field") for risk in remaining}
                    review_payload["minimum_edit_fields"] = [
                        field for field in review_payload.get("minimum_edit_fields") or []
                        if field in remaining_fields]
        except BusinessAgentSourceCorrectionError as exc:
            raise AnsweredReviewExecutionError("answered_review_source_rejected", str(exc)) from exc
        owner_command = deepcopy(source_candidate.command)
        owner_payload = strip_retired_replay_fact_fields(owner_command["payload"])
        # The editable draft carries the actual source provenance even if a
        # different field remains unanswered and this call returns partial.
        review_payload["editable_owner_command"] = deepcopy(owner_command)

    # 所有者明确选了“按原样入账”（统一处理入口的 apply_as_is）：不改任何字段，按待审单内容
    # 原样走 Owner，与网页审核页直接“通过”同一口径；其余答复仍须至少改一个正式字段。
    confirm_as_is = resolution.get("confirm_as_is") is True
    if confirm_as_is and (
        disposition != "apply" or field_updates or master_data_resolutions
        or resolution.get("customer_sales_policy") or occurrence_decision is not None
    ):
        raise AnsweredReviewExecutionError(
            "answered_review_confirm_as_is_conflict",
            "confirm_as_is applies the Review payload unchanged and takes no other resolution",
        )
    if (
        disposition == "apply"
        and not confirm_as_is
        and not field_updates
        and not master_data_resolutions
        and not resolution.get("customer_sales_policy")
        and occurrence_decision is None
        and requested_action is None
    ):
        raise AnsweredReviewExecutionError(
            "answered_review_resolution_empty",
            "resolution must change at least one formal field",
        )
    # Answered corrections are remembered against the pre-answer wording, so
    # the editable payload is snapshotted before any pointer is written back.
    alias_original_payload = (
        deepcopy(owner_payload) if disposition == "apply" else None
    )
    _apply_answered_field_updates(owner_payload, record_type, field_updates)
    action_evidence = None
    # 所有者 2026-11-14 原话：“两笔数据按照可能性最大的记录 但是备注要备注上思考过程自己为什么这么选择，
    # 以后碰到类似情况都要这样，怀疑的事件都可以加备注字段”；2026-11-27 又答“证据明确就照记”。
    # 负责方动作也一样：值班台凭自己重看的来源可以执行，理由写进 answer_text、由负责方记进备注；
    # 要不要先问所有者由值班台按规矩判断，入口不一刀切（所有者 2026-09-03 原话：“我的设想里 除非这个
    # 异常确实是数据出问题，那么值班台确实解决不了的可以上报”）。
    if requested_action is not None:
        action_id, action, arguments = requested_action
        try:
            action_evidence = {
                "action_id": action_id,
                "parameters": action.prepare(
                    review_payload=review_payload, arguments=arguments,
                    actor=actor, basis=normalized_answer or "只读预览",
                ),
            }
        except ValueError as exc:
            raise AnsweredReviewExecutionError("answered_review_business_action_rejected", str(exc)) from exc

    # 整条来源按“忽略”结案（如同票补充证据、已记过）：预览和执行交同一份忽略命令给负责方，
    # 值班台才能照常 预览 → 执行 → 回读。
    terminal_record_type = record_type
    if disposition == "ignore_source":
        terminal_record_type = "ignore"
        owner_payload = {
            "reason": normalized_answer or "只读预览",
            "source_kind": str(message.msg_type or "").strip() or None,
        }

    if preview_only:
        from backend.kernel.runtime.public import preview_only as owner_preview_only
        from .business_agent_owner import preview_owner_command

        # 答复里要新建或选定的主数据（如按所有者原话新建客户）在保存点里照执行时一样建好、绑上，
        # 预览完整个保存点回滚；外部账本（ERPNext）那边在“只预览”里只算不存，执行时才真建（#2877）。
        try:
            with owner_preview_only():
                master_data_preview = await _bind_answered_master_data(
                    db, master_data_resolutions=master_data_resolutions, owner_payload=owner_payload,
                    review_payload=review_payload, record_type=record_type, reclassifying=reclassifying, actor=actor,
                ) if master_data_resolutions else []
            customer_policy_preview = await _answered_customer_policy(
                db, resolution=resolution, payload=owner_payload, record_type=record_type,
                event_key=event_key, answer_id=normalized_answer_id, answer_text=normalized_answer,
                actor=actor, dry_run=True,
            )
            with owner_preview_only():
                candidate, *_ = await prepare_business_agent_review_edit(
                    db=db, review=review, message=message, record_type=terminal_record_type,
                    edited_payload=owner_payload, reviewer=actor,
                    answered_review_field_updates=field_updates, answered_review_action=action_evidence,
                    source_correction_candidate=source_candidate,
                )
                preview = await preview_owner_command(db, candidate=candidate)
        except (BusinessAgentCompileError, BusinessAgentManualReviewError, BusinessAgentOwnerError) as exc:
            raise AnsweredReviewExecutionError("answered_review_owner_rejected", str(exc)) from exc
        finally:
            if preview_savepoint.is_active:
                await preview_savepoint.rollback()
        return {
            "schema_version": "answered_review_execution.v1", "status": preview.status,
            "review_id": review_id, "source_message_id": source_message_id,
            "record_type": terminal_record_type, "disposition": disposition, "confirmed_field_updates": field_updates,
            "business_action": action_evidence, "owner_preview": preview.to_payload(),
            **({"master_data_preview": master_data_preview} if master_data_preview else {}),
            **({"customer_sales_policy_preview": customer_policy_preview} if customer_policy_preview is not None else {}),
            **({"confirmed_distinct_occurrence": True} if occurrence_decision is not None else {}),
            **({"source_correction_candidate": True} if source_candidate is not None else {}),
            "transaction_committed": False,
        }

    await _answered_customer_policy(
        db, resolution=resolution, payload=owner_payload, record_type=record_type,
        event_key=event_key, answer_id=normalized_answer_id, answer_text=normalized_answer,
        actor=actor, dry_run=True,
    )
    if (
        disposition == "apply"
        and field_updates
        and not master_data_resolutions
        and not reclassifying
    ):
        combined_preview = None
        if source_candidate is not None:
            from .business_agent_typed_command_compiler import compile_human_review_edit
            combined = compile_human_review_edit(
                agent_name=source_candidate.agent_name, record_type=record_type,
                business_date=str(owner_payload.get("business_date") or source_candidate.business_date),
                source_key=source_candidate.source_key, source_refs=source_candidate.source_refs,
                original_command=source_candidate.command, edited_payload=owner_payload,
                reviewer=actor, answered_review_field_updates=field_updates,
            )
            combined_preview = await preview_owner_command(db, candidate=combined)
            # Use the existing Review projection shape and the actual Owner
            # normalized payload, so a retry cannot replace its reduced command
            # with compiler metadata and falsely report another draft write.
            normalized = combined_preview.normalized_command
            review_payload["editable_owner_command"] = {
                key: deepcopy(normalized.get(key))
                for key in ("schema_version", "record_type", "business_date", "source_refs",
                            "payload", "formal_context", "evidence")
            }
            owner_payload = deepcopy(normalized["payload"])
        open_edit_fields = {
            str(item).strip()
            for item in review_payload.get("minimum_edit_fields") or []
            if str(item).strip()
        }
        answered_paths = _answered_review_fields(
            owner_payload, field_updates, open_edit_fields, record_type=record_type,
        )
        if combined_preview is not None and isinstance(combined_preview.preview_result, dict):
            # A changed input is not a resolved field when its formal Owner
            # still reports a risk there (e.g. incomplete relation evidence).
            answered_paths -= {normalize_materialized_field_path(risk.get("field"))
                               for risk in combined_preview.risks}
        answered_paths -= await _new_review_risk_fields(
            db, review_payload=review_payload, answered_paths=answered_paths,
            answer_id=normalized_answer_id, event_key=event_key,
        )
        inapplicable_fields = _owner_inapplicable_review_fields(
            review_payload=review_payload, owner_payload=owner_payload, record_type=record_type,
            owner_preview=combined_preview,
        )
        if inapplicable_fields:
            # Preserve the removed risk evidence in the draft audit as well as
            # its original immutable Decision; do not call it a confirmed value.
            review_payload["owner_inapplicable_review_risks"] = [
                deepcopy(risk) for risk in review_payload.get("risks") or []
                if isinstance(risk, dict)
                and normalize_materialized_field_path(risk.get("field")) in inapplicable_fields
            ]
            answered_paths |= inapplicable_fields
        if open_edit_fields - answered_paths:
            original_draft = review.suggested_data_json
            remaining_risks, remaining_fields = (
                await _persist_partial_review_field_resolution(
                    db,
                    review=review,
                    message=message,
                    review_payload=review_payload,
                    owner_payload=owner_payload,
                    answered_paths=answered_paths,
                )
            )
            await db.flush()
            return {
                "schema_version": "answered_review_execution.v1",
                "status": "partial_resolution_recorded",
                "event_key": event_key,
                "review_id": review_id,
                "source_message_id": source_message_id,
                "answer_id": normalized_answer_id,
                "risks": remaining_risks,
                "remaining_edit_fields": remaining_fields,
                "transaction_committed": False,
                "master_data_changes_rolled_back": False,
                "confirmed_field_updates": deepcopy(field_updates),
                "review_draft_persisted": review.suggested_data_json != original_draft,
                "formal_readback_verified": False,
                "answer_authority": answer_authority,
            }

    if operation is not None:
        if master_data_resolutions:
            await operation.record(phase="checking_master_data", master_data=master_data_resolutions)
        else:
            await operation.record(phase="executing")
    master_data_readback = await _bind_answered_master_data(
        db, master_data_resolutions=master_data_resolutions, owner_payload=owner_payload,
        review_payload=review_payload, record_type=record_type, reclassifying=reclassifying, actor=actor,
    )

    completion = dict(record_type=record_type, terminal_record_type=terminal_record_type, disposition=disposition,
                      owner_payload=owner_payload, alias_original_payload=alias_original_payload,
                      action_evidence=action_evidence, master_data_readback=master_data_readback,
                      original_decision_id=str(review_payload.get("decision_id") or "").strip() or None)
    if operation is not None:
        operation.completion = completion

    try:
        result = await apply_business_agent_review_edit(
            db=db,
            review=review,
            message=message,
            record_type=terminal_record_type,
            edited_payload=owner_payload,
            reviewer=actor,
            terminal_review_status="modified",
            authenticated_actor=_experience_actor(answer_authority, actor),
            answered_review_field_updates=deepcopy(field_updates),
            source_correction_candidate=source_candidate,
            **({"answered_review_action": action_evidence} if action_evidence is not None else {}),
        )
    except (
        BusinessAgentCompileError,
        BusinessAgentManualReviewError,
        BusinessAgentOwnerError,
        # The Owner re-projects the Review in the same call, so its projection
        # rejection is one more business answer to relay, not an untyped leak
        # that a sync caller can only report as a raw traceback.
        BusinessAgentReviewV2Error,
    ) as exc:
        raise AnsweredReviewExecutionError(
            "answered_review_owner_rejected",
            str(exc),
        ) from exc
    if result.get("status") != "applied":
        # A blocked Owner must not leave a half-created master-data entity.
        # Reusing an already formal entity creates none, so that answer stays
        # with the Review draft the blocked Owner just re-projected; otherwise
        # this round would discard its own continuation handle and the next
        # round would rediscover the identical risk.
        created_master_data = [
            item for item in master_data_readback if not item.get("reused")
        ]
        if created_master_data:
            await db.rollback()
            return {
                "schema_version": "answered_review_execution.v1",
                "status": "still_blocked",
                "event_key": event_key,
                "review_id": review_id,
                "source_message_id": source_message_id,
                "risks": result.get("risks") or [],
                "transaction_committed": False,
                "master_data_changes_rolled_back": False,
                "master_data": master_data_readback,
                "formal_readback_verified": False,
                "answer_authority": answer_authority,
            }
        await db.flush()
        return {
            "schema_version": "answered_review_execution.v1",
            "status": "partial_resolution_recorded",
            "event_key": event_key,
            "review_id": review_id,
            "source_message_id": source_message_id,
            "answer_id": normalized_answer_id,
            "risks": result.get("risks") or [],
            "transaction_committed": False,
            "master_data_changes_rolled_back": False,
            "confirmed_field_updates": deepcopy(field_updates),
            "master_data": master_data_readback,
            "review_draft_persisted": True,
            "formal_readback_verified": False,
            "answer_authority": answer_authority,
        }
    return await _finish_answered_owner(
        db, result=result, review=review, message=message, resolution=resolution, event_key=event_key,
        normalized_answer_id=normalized_answer_id, normalized_answer=normalized_answer,
        answer_authority=answer_authority, actor=actor, **completion,
    )


async def _finish_answered_owner(db, *, result, review, message, resolution, event_key, normalized_answer_id,
                                normalized_answer, answer_authority, actor, record_type, terminal_record_type, disposition,
                                owner_payload, alias_original_payload, action_evidence, master_data_readback,
                                original_decision_id):
    review_id, source_message_id = review.id, message.id
    if resolution.get("customer_sales_policy") is not None and not (result.get("readback") or {}).get("verified"):
        raise AnsweredReviewExecutionError("answered_review_customer_policy_owner_unverified",
                                           "customer policy requires verified document readback")
    customer_policy = await _answered_customer_policy(
        db, resolution=resolution, payload=owner_payload, record_type=record_type,
        event_key=event_key, answer_id=normalized_answer_id, answer_text=normalized_answer, actor=actor,
    )
    finalize_binding = finalize_binding_for_review(message, terminal_record_type)
    if finalize_binding is not None:
        await finalize_binding.finalize_review_linked_context(
            db=db,
            primary_message_id=int(message.id),
            record_type=terminal_record_type,
            payload=owner_payload,
            parse_status="reviewed",
            original_decision_id=original_decision_id,
        )
    await db.flush()
    owner_readback = dict(result.get("readback") or {})
    remembered_aliases: list[dict[str, Any]] = []
    if (
        disposition == "apply"
        and alias_original_payload is not None
        and bool(owner_readback.get("verified"))
    ):
        alias_outcome = await remember_review_confirmed_aliases(
            db,
            corrections=review_alias_corrections(
                original_payload=alias_original_payload,
                final_payload=owner_payload,
            ),
            source_scope=str(getattr(message, "group_name", "") or ""),
            reviewer=actor,
            source_key_prefix=f"wechat-review:{review_id}",
        )
        remembered_aliases = alias_outcome["remembered"]
        if alias_outcome["notes"]:
            owner_readback["alias_notes"] = alias_outcome["notes"]
    return {
        "schema_version": "answered_review_execution.v1",
        "status": "applied",
        "event_key": event_key,
        "review_id": review_id,
        "source_message_id": source_message_id,
        "record_type": terminal_record_type,
        "disposition": disposition,
        "review_status": review.review_status,
        "message_parse_status": message.parse_status,
        "answer_id": normalized_answer_id,
        "answer_authority": answer_authority,
        "decision_id": result.get("decision_id"),
        "owner_command_hash": result.get("owner_command_hash"),
        "owner_readback": owner_readback,
        **({"customer_sales_policy": customer_policy} if customer_policy is not None else {}),
        **({"business_action": action_evidence} if action_evidence is not None else {}),
        "master_data": master_data_readback,
        "remembered_spec_aliases": [
            {
                "raw": item["raw"],
                "canonical": item["canonical"],
                "spec_id": item["entity_id"],
            }
            for item in remembered_aliases
            if item["domain"] == "spec"
        ],
        "remembered_master_data_aliases": remembered_aliases,
        "transaction_committed": False,
        "formal_readback_verified": bool(
            (result.get("readback") or {}).get("verified")
        ),
    }


async def confirmed_distinct_occurrence(db: AsyncSession, *, record_type: str, source_message_id: int,
                                        identity: dict[str, Any]) -> bool:
    """Read the exact human answer already bound to this source and collision identity."""
    reviews = await list_reviews(
        "wechat", source_ids=[source_message_id], types=[record_type], statuses=("pending", "modified"),
    )
    for review in reviews:
        payload = _json_object(review.suggested_data_json, code="answered_review_payload_invalid")
        confirmation = payload.get("confirmed_distinct_occurrence") or {}
        if confirmation.get("identity") != identity:
            continue
        try:
            await _verify_answer_authority(db, event_key=f"wechat-review:{review.id}",
                answer_id=confirmation["answer_id"], answer_text=confirmation["answer_text"])
        except (AnsweredReviewExecutionError, KeyError):
            continue
        return True
    return False


async def run_answered_wechat_review_transaction(
    session_factory: Any,
    *,
    event_key: str,
    review_id: int,
    source_message_id: int,
    answer_id: str,
    answer_text: str,
    resolution: dict[str, Any] | None = None,
    mode: str = "apply",
    inventory_provider: Any | None = None,
    refresh_presentations: Any | None = None,
) -> dict[str, Any]:
    """答复待审单的统一事务编排入口（MCP 与云端值班台进程内直调共用）。

    负责预览/执行状态机、操作锁续办、可选晶体片盘点联动、正式单据回读校验、
    事务提交、消息展示刷新与进程内读缓存作废。
    """

    from contextlib import AsyncExitStack, nullcontext

    from backend.kernel.runtime.public import (
        invalidate_business_read_caches,
        preview_only as owner_preview_only,
    )
    from . import review_todo_store

    if mode not in {"apply", "preview"}:
        raise AnsweredReviewExecutionError("answered_review_mode_invalid", "mode must be preview or apply")
    preview_only = mode == "preview"
    normalized_resolution = resolution if isinstance(resolution, dict) else {}
    raw_stocktake = normalized_resolution.get("slice_inventory_stocktake")
    operation = None if preview_only else review_todo_store.AnsweredReviewOperation()
    async with session_factory() as session, AsyncExitStack() as cleanup:
        if operation is None:
            cleanup.enter_context(owner_preview_only())
        else:
            cleanup.push_async_callback(operation.release)
        try:
            result = await execute_answered_wechat_review(
                session,
                event_key=str(event_key or ""),
                review_id=int(review_id or 0),
                source_message_id=int(source_message_id or 0),
                answer_id=str(answer_id or ""),
                answer_text=str(answer_text or ""),
                resolution=normalized_resolution,
                **({"preview_only": True} if preview_only else {"operation": operation}),
            )
        except review_todo_store.ReviewStoreConflict as exc:
            await session.rollback()
            raise AnsweredReviewExecutionError("answered_review_operation_conflict", str(exc)) from exc
        except AnsweredReviewExecutionError:
            await session.rollback()
            raise

        if preview_only:
            preview_payload = ((result.get("owner_preview") or {}).get("normalized_command") or {}).get("payload")
            if raw_stocktake and isinstance(preview_payload, dict):
                # 晶体片盘点和执行走同一个库存负责方：保存点里按预览模式只算不写，算完回滚。
                if inventory_provider is None:
                    raise AnsweredReviewExecutionError(
                        "mcp_interface_provider_missing",
                        "answered_review_inventory provider is not registered",
                    )
                savepoint = await session.begin_nested()
                try:
                    with owner_preview_only():
                        result["inventory_preview"] = await inventory_provider.apply_stocktake(
                            session,
                            event_key=str(event_key or ""),
                            answer_id=str(answer_id or ""),
                            owner_payload=preview_payload,
                            stocktake=raw_stocktake,
                            source_message_id=int(source_message_id or 0) or None,
                            answer_text=str(answer_text or ""),
                        )
                except inventory_provider.error_type as exc:
                    raise AnsweredReviewExecutionError(exc.code, exc.message) from exc
                finally:
                    if savepoint.is_active:
                        await savepoint.rollback()
            await session.rollback()
            return result

        if raw_stocktake and operation.state["phase"] != "complete" and str(result.get("status") or "") in {
            "applied",
            "already_applied",
        }:
            if inventory_provider is None:
                raise AnsweredReviewExecutionError(
                    "mcp_interface_provider_missing",
                    "answered_review_inventory provider is not registered",
                )
            review = await review_todo_store.get_wechat_review(int(review_id or 0))
            if review is None:
                await session.rollback()
                raise AnsweredReviewExecutionError(
                    "answered_review_formal_readback_missing",
                    "formal Review readback is missing",
                )
            try:
                owner_payload = json.loads(review.final_data_json or "{}")
            except (TypeError, ValueError, json.JSONDecodeError) as exc:
                await session.rollback()
                raise AnsweredReviewExecutionError(
                    "answered_review_formal_readback_invalid",
                    "formal Review payload readback is invalid",
                ) from exc
            if not isinstance(owner_payload, dict):
                await session.rollback()
                raise AnsweredReviewExecutionError(
                    "answered_review_formal_readback_invalid",
                    "formal Review payload readback must be an object",
                )
            try:
                checking = operation.state.get("stocktake_started", False)
                if not checking:
                    await operation.record(stocktake_started=True)
                savepoint = await session.begin_nested() if checking else None
                try:
                    with owner_preview_only() if checking else nullcontext():
                        result["inventory_readback"] = await inventory_provider.apply_stocktake(
                            session,
                            event_key=str(event_key or ""),
                            answer_id=str(answer_id or ""),
                            owner_payload=owner_payload,
                            stocktake=raw_stocktake,
                            source_message_id=review.wechat_message_id,
                            answer_text=str(answer_text or ""),
                        )
                finally:
                    if savepoint is not None and savepoint.is_active:
                        await savepoint.rollback()
                if checking and not (
                    result["inventory_readback"].get("stock_entries")
                    and result["inventory_readback"].get("reused")
                ):
                    result["inventory_readback"]["verified"] = False
            except inventory_provider.error_type as exc:
                await session.rollback()
                raise AnsweredReviewExecutionError(exc.code, exc.message) from exc
            result["status"] = "applied" if result["inventory_readback"].get("verified") else "recovery_needs_review"
            result["formal_readback_verified"] = bool(result["inventory_readback"].get("verified"))

        status = str(result.get("status") or "")
        if status == "applied" or (
            status == "partial_resolution_recorded"
            and result.get("review_draft_persisted")
        ):
            await session.commit()
            result["transaction_committed"] = True
            raw_target_source_id = result.get("source_message_id") or source_message_id
            target_source_id = int(raw_target_source_id) if raw_target_source_id else 0
            if refresh_presentations is not None and target_source_id > 0:
                result["presentation_refresh_succeeded"] = await refresh_presentations(
                    session,
                    source_ids=[target_source_id],
                )
            else:
                result["presentation_refresh_succeeded"] = None
            if status == "applied":
                invalidate_business_read_caches()
        elif status in {"already_applied", "partial_resolution_recorded"}:
            result["presentation_refresh_succeeded"] = None

        if operation.state["phase"] != "complete":
            if status in {"applied", "already_applied", "already_resolved"}:
                await operation.record(phase="complete", result=result)
            elif (
                status in {"partial_resolution_recorded", "still_blocked"}
                and not operation.state.get("decision_id")
                and not operation.state.get("master_data")
            ):
                await operation.record(phase="partial")
        return result
