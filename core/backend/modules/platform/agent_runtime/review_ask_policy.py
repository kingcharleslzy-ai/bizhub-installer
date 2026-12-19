"""Which compiled doubts still ask a human (the three ask classes).

A Review is created only for (1) a key value that is unreadable, missing or
read inconsistently, (2) a contradiction with or duplicate of an existing
formal record, or (3) something the system does not know yet.  Each Review
risk code belongs to exactly one of those classes (``REVIEW_ASK_CLASSES``).

This module holds the generic rules that settle the remaining doubts
deterministically, for every record type alike:

* a model's own doubt on a field is settled when an independent readable read
  of the same field agreed with the primary value on every source;
* one field is asked once: a structured primary/blind conflict replaces the
  looser source-text conflict on the same field and sources.

The functions are pure over the compiled risks, payload and visual reads, so a
history replay can apply the same policy to stored Reviews.
"""

from __future__ import annotations

from typing import Any

from .business_agent_registry import REVIEW_ASK_CLASSES, review_ask_class

# The ask-class order shown to humans: what to read, then what disagrees with
# the books, then what is new.
ASK_CLASS_ORDER = tuple(REVIEW_ASK_CLASSES)

CONFIRMED_READING_BASIS = "independent_readable_visual_exact_match"
_READING_DOUBT_CODES = frozenset(
    {"visual_value_unreadable", "formal_relation_ambiguous"}
)

def ask_class_zh(code: Any) -> str | None:
    ask_class = review_ask_class(str(code or ""))
    return REVIEW_ASK_CLASSES.get(ask_class) if ask_class else None


def ask_class_rank(ask_class: Any) -> int:
    return (
        ASK_CLASS_ORDER.index(ask_class)
        if ask_class in ASK_CLASS_ORDER
        else len(ASK_CLASS_ORDER)
    )


def order_by_ask_class(risks: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Stable order: unclear values first, then record conflicts, then new."""

    return sorted(
        risks,
        key=lambda risk: ask_class_rank(review_ask_class(str(risk.get("code") or ""))),
    )


def _field(value: Any) -> str:
    return str(value or "").strip()


def _sources(risk: dict[str, Any], default: list[str]) -> set[str]:
    return {
        str(source_ref)
        for source_ref in risk.get("source_refs") or default
        if str(source_ref)
    }


def settle_review_risks(
    *,
    candidate_ref: str,
    candidate_source_refs: list[str],
    visual_verification: dict[str, Any] | None,
    risks: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Drop doubts the generic rules settle; return kept risks and audit rows."""

    confirmed: dict[str, set[str]] = {}
    for read in (visual_verification or {}).get("blind_reads") or []:
        if (
            isinstance(read, dict)
            and str(read.get("candidate_ref") or "") == candidate_ref
            and read.get("readability") == "readable"
            and read.get("read_value") not in (None, "")
            and read.get("values_match") is True
        ):
            confirmed.setdefault(
                _field(read.get("field")), set()
            ).add(str(read.get("source_ref") or ""))
    structured_conflicts: dict[str, set[str]] = {}
    for risk in risks:
        observed = risk.get("observed_value")
        if (
            str(risk.get("code") or "") == "visual_value_conflict"
            and isinstance(observed, dict)
            and observed.get("primary") not in (None, "")
            and observed.get("blind") not in (None, "")
        ):
            structured_conflicts.setdefault(
                _field(risk.get("field")), set()
            ).update(_sources(risk, candidate_source_refs))

    kept: list[dict[str, Any]] = []
    audit: list[dict[str, Any]] = []
    for risk in risks:
        code = str(risk.get("code") or "")
        field = _field(risk.get("field"))
        sources = _sources(risk, candidate_source_refs)
        if (
            code in _READING_DOUBT_CODES
            and risk.get("observed_value") is None
            and field
            and sources
            and sources <= confirmed.get(field, set())
        ):
            audit.append(
                {
                    "field": str(risk.get("field") or ""),
                    "source_refs": sorted(sources),
                    "basis": CONFIRMED_READING_BASIS,
                }
            )
            continue
        if (
            code == "source_text_conflict"
            and field
            and sources & structured_conflicts.get(field, set())
        ):
            continue
        kept.append(risk)
    return kept, audit
