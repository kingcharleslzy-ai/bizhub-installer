"""One shared remember-alias path for every review write terminal.

A human correction from one historical wording (``10*10*11``) to a formal
value (``10.4*10.4*11``) is management confirmation of that wording.  Both the
manual review terminal and the answered-review terminal therefore feed the
same corrections into :func:`remember_review_confirmed_aliases`, which only
ever writes through the formal alias Owner and never blocks the apply.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from .business_agent_review_experience_event_service import (
    derive_confirmed_field_evidence,
)
from .public import compiler_policy
from .semantic_fact_helpers import (
    MASTER_DATA_NAME_FIELD_DOMAINS,
    PARTY_NAME_FIELD_ROLES,
)

REVIEW_ALIAS_DOMAINS = ("party", "spec", "unit")

_REVIEW_ALIAS_LABELS = {"party": "往来方", "spec": "规格", "unit": "单位"}


def _review_alias_field_domain(field: str) -> str | None:
    """Domain of a confirmed name field; a party only in a trading role."""

    leaf = str(field or "").rsplit(".", 1)[-1]
    domain = MASTER_DATA_NAME_FIELD_DOMAINS.get(leaf)
    if domain == "party" and not PARTY_NAME_FIELD_ROLES[leaf]:
        return None
    return domain


def _pointer_for_field(field: str) -> str:
    """``entries[0].spec`` -> ``/entries/0/spec`` for alias provenance keys."""

    return "/" + str(field).replace("[", "/").replace("]", "").replace(".", "/")


def review_alias_corrections(
    *,
    original_payload: Mapping[str, Any] | None,
    final_payload: Mapping[str, Any] | None,
) -> list[dict[str, Any]]:
    """Changed party/spec/unit wording leaves as alias correction candidates."""

    evidence = derive_confirmed_field_evidence(
        original_payload=original_payload,
        final_payload=final_payload,
    )
    if evidence is None or evidence.resolution_kind != "field_corrected":
        return []
    corrections: list[dict[str, Any]] = []
    for field in evidence.confirmed_fields:
        domain = _review_alias_field_domain(field)
        if domain is None:
            continue
        raw = evidence.source_original_values.get(field)
        final = evidence.confirmed_values.get(field)
        if not isinstance(raw, str) or not isinstance(final, str):
            continue
        raw_text = raw.strip()
        final_text = final.strip()
        if not raw_text or not final_text or raw_text == final_text:
            continue
        corrections.append(
            {
                "domain": domain,
                "pointer": _pointer_for_field(field),
                "raw_text": raw_text,
                "final_text": final_text,
            }
        )
    return corrections


async def _unique_active_exact_entity_id(
    db: AsyncSession, *, domain: str, raw_text: str, source_scope: str
) -> int | None:
    """Close one wording to exactly one active formal entity, or None."""

    search = await compiler_policy().context_data.search_master_data(
        db,
        domain=domain,
        raw_text=raw_text,
        source_scope=source_scope,
        limit=10,
    )
    exact_ids = {
        int(item["entityId"])
        for item in search.get("candidates") or []
        if str(item.get("status") or "") == "active"
        and float(item.get("score") or 0) >= 0.99
        and str(item.get("matchMethod") or "")
        in compiler_policy().services.SERVER_EXACT_MATCH_METHODS
    }
    return next(iter(exact_ids)) if len(exact_ids) == 1 else None


async def remember_review_confirmed_aliases(
    db: AsyncSession,
    *,
    corrections: Sequence[Mapping[str, Any]],
    source_scope: str,
    reviewer: str,
    source_key_prefix: str,
) -> dict[str, Any]:
    """Remember corrected historical wording as confirmed master-data aliases.

    Aliases are written only through the formal alias Owner inside a
    savepoint, so one failing wording never rolls back the applied business
    fact.  An alias names the entity itself, never "the entity in this role":
    no business role is attached, and the source group is provenance only.  A wording already owned by another formal entity is never rebound;
    it is reported as an ``alias_conflict`` instead.
    """

    remembered: list[dict[str, Any]] = []
    notes: list[str] = []
    conflicts: list[dict[str, Any]] = []
    for correction in corrections:
        domain = str(correction.get("domain") or "").strip().casefold()
        if domain not in REVIEW_ALIAS_DOMAINS:
            continue
        pointer = str(correction.get("pointer") or "")
        raw_text = str(correction.get("raw_text") or "").strip()
        final_text = str(correction.get("final_text") or "").strip()
        label = _REVIEW_ALIAS_LABELS[domain]
        if not raw_text or not final_text or raw_text == final_text:
            continue
        entity_id = await _unique_active_exact_entity_id(
            db, domain=domain, raw_text=final_text, source_scope=source_scope
        )
        if entity_id is None:
            notes.append(
                f"{pointer}: 修正写法“{final_text}”未闭合到唯一正式{label}，未记别名"
            )
            continue
        raw_entity_id = await _unique_active_exact_entity_id(
            db, domain=domain, raw_text=raw_text, source_scope=source_scope
        )
        if raw_entity_id is not None:
            # Wording the formal tables already close on their own needs no
            # second identity; a normalization-only rewrite closes onto the
            # same entity.  Closing onto a different one means another formal
            # entity already owns this wording: never rebind it here.
            if raw_entity_id != entity_id:
                conflicts.append(
                    {
                        "kind": "alias_conflict",
                        "domain": domain,
                        "pointer": pointer,
                        "alias": raw_text,
                        "existing_entity_id": raw_entity_id,
                        "resolved_entity_id": entity_id,
                    }
                )
                notes.append(
                    f"{pointer}: 写法“{raw_text}”已绑定其他正式{label}，未改绑"
                )
            continue
        try:
            # savepoint 隔离：别名写入失败只回滚本条，主事务可继续提交。
            async with db.begin_nested():
                row = await compiler_policy().services.remember_management_confirmed_alias(
                    db,
                    domain=domain,
                    raw_text=raw_text,
                    entity_id=entity_id,
                    business_role="",
                    source_scope=source_scope,
                    reviewer=reviewer,
                    source_key=(
                        f"{source_key_prefix}:{domain}-alias:{pointer}"
                    ),
                    review_note=f"审核修正确认的{label}写法",
                )
        except IntegrityError as exc:
            notes.append(f"{pointer}: 记别名失败（{exc}），不影响本次入账")
            continue
        except ValueError:
            # The alias Owner's own collision checks fail closed: a wording
            # already bound to another formal entity is never rebound here.
            conflicts.append(
                {
                    "kind": "alias_conflict",
                    "domain": domain,
                    "pointer": pointer,
                    "alias": raw_text,
                    "resolved_entity_id": entity_id,
                }
            )
            notes.append(
                f"{pointer}: 写法“{raw_text}”已绑定其他正式{label}，未改绑"
            )
            continue
        if row is None:
            # The Owner folded this wording into an existing identity itself.
            continue
        remembered.append(
            {
                "domain": domain,
                "pointer": pointer,
                "raw": raw_text,
                "canonical": final_text,
                "entity_id": entity_id,
            }
        )
    return {"remembered": remembered, "notes": notes, "conflicts": conflicts}
