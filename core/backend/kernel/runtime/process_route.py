"""A generic ordered process route: sequence, terminals, rework, interleaving.

No customer literal lives here: each company configures one
:class:`ProcessRoute` from its own reviewed vocabulary.  The route answers the
one question every write gate asks -- "may this step be reported now, after
the steps this thing already went through?" -- so no caller re-implements the
traversal.  Domain-specific lifecycle rules (run grouping, same-day
conflicts, cycle gaps) stay with the domain and build on these primitives.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import date
from typing import Any, Literal, Sequence


@dataclass(frozen=True, slots=True)
class RepeatableSteps:
    """One family of repeatable steps, 1st..Nth time (e.g. seeding, second seeding ...).

    Inside the family the written ordinal and order are not trusted: the same
    thing reporting a family step again within ``window_days`` of its latest
    family step is the next time; a later repeat is more likely a wrong id or
    a misread and goes to a person.
    """

    steps: tuple[str, ...]
    window_days: int


@dataclass(frozen=True, slots=True)
class RepeatOutcome:
    """``next``: record ``step`` (the next ordinal); ``gap``: too long after the latest one."""

    kind: Literal["next", "gap"]
    step: str
    previous_step: str
    previous_date: date
    gap_days: int


@dataclass(frozen=True, slots=True)
class ProcessRoute:
    """One ordered route of steps plus the transitions that bend it.

    ``steps`` is the reviewed sequence (first = the cycle start);
    ``terminal`` names the steps that close the route; ``rework`` lists
    allowed ``(previous, next)`` step-back pairs; ``interleavable`` lists
    unordered pairs that may be reported in either order.
    """

    steps: tuple[str, ...]
    terminal: frozenset[str] = frozenset()
    rework: frozenset[tuple[str, str]] = frozenset()
    interleavable: tuple[frozenset[str], ...] = ()
    repeatable: tuple[RepeatableSteps, ...] = ()
    _orders: dict[str, int] = field(default_factory=dict, repr=False, compare=False)

    def __post_init__(self) -> None:
        if len(set(self.steps)) != len(self.steps):
            raise ValueError("process_route_duplicate_step")
        orders = {step: index + 1 for index, step in enumerate(self.steps)}
        object.__setattr__(self, "_orders", orders)

    @property
    def cycle_start(self) -> str | None:
        return self.steps[0] if self.steps else None

    def order(self, step: str | None) -> int | None:
        """The step's position in the sequence (1-based); ``None`` when off-route."""

        if not step:
            return None
        return self._orders.get(step)

    def is_terminal(self, step: str | None) -> bool:
        return step in self.terminal

    def is_interleave(self, first: str | None, second: str | None) -> bool:
        if not first or not second:
            return False
        return frozenset({first, second}) in self.interleavable

    def is_rework(self, previous_step: str | None, step: str | None) -> bool:
        """Whether ``(previous, step)`` is a declared rework pair."""

        if not previous_step or not step:
            return False
        return (previous_step, step) in self.rework

    def can_follow(self, previous_step: str | None, step: str) -> bool:
        """Whether a thing whose latest reported step is ``previous_step`` may report ``step``."""

        step_order = self.order(step)
        if step_order is None:
            return False
        previous_order = self.order(previous_step)
        if previous_order is None:
            return step == self.cycle_start
        if step == self.cycle_start:
            return previous_step in self.terminal or previous_step == self.cycle_start
        if previous_order <= step_order:
            return True
        if previous_step in self.terminal:
            return False
        return self.is_interleave(previous_step, step) or self.is_rework(previous_step, step)

    def first_backward(
        self, history: Sequence[Any], step: str, *, step_of: Any = None
    ) -> tuple[Any, Any] | None:
        """The most recent history entry ``step`` goes back behind, as ``(previous, step)``.

        ``history`` is chronologically ordered; ``step_of`` extracts each
        entry's step (an entry that already is a step string needs no
        extractor).  A declared rework pair or interleavable pair never
        counts as going back; ``None`` means the step is in order.
        """

        for previous in reversed(list(history)):
            previous_step = previous if step_of is None else step_of(previous)
            previous_order = self.order(previous_step)
            step_order = self.order(step)
            if (
                previous_order is not None
                and step_order is not None
                and step_order < previous_order
                and not self.is_rework(previous_step, step)
                and not self.is_interleave(previous_step, step)
            ):
                return (previous, step)
        return None


    def repeat_outcome(
        self, history: Sequence[tuple[str, date]], step: str, on: date
    ) -> RepeatOutcome | None:
        """Compare any reported family step with this run's latest earlier family step.

        ``history`` is this run's ``(step, date)`` entries.  ``None`` when the
        step is not in a family or the run has no family step before that day.
        """

        family = next((item for item in self.repeatable if step in item.steps), None)
        if family is None:
            return None
        earlier = [(name, day) for name, day in history if name in family.steps and day < on]
        if not earlier:
            return None
        previous_step, previous_date = max(earlier, key=lambda item: (item[1], family.steps.index(item[0])))
        latest = family.steps.index(previous_step)
        gap = (on - previous_date).days
        if gap <= family.window_days and latest + 1 < len(family.steps):
            return RepeatOutcome("next", family.steps[latest + 1], previous_step, previous_date, gap)
        return RepeatOutcome("gap", step, previous_step, previous_date, gap)


__all__ = ["ProcessRoute", "RepeatOutcome", "RepeatableSteps"]
