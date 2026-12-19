"""Module business-text labels resolved from the installed Agent Host.

Each enabled module declares its agent names, tool identifiers and business
wording in its own manifest ``business_text.labels`` (an open string map), so
the platform shells keep no customer literals.  A module that declares
``semantic_agent_kind`` groups its labels under that kind: the platform asks
for the semantic agent names of a kind, or for one declared label value,
instead of comparing hard-coded agent names.  A Profile without the declaring
module resolves to empty values, never to a rejection.
"""

from __future__ import annotations

from typing import Any, Mapping


def assemble_business_text_labels(registry: Any) -> dict[str, dict[str, str]]:
    """Extract every enabled module's declared business-text label map."""

    labels_by_module: dict[str, dict[str, str]] = {}
    for module in registry.payload.get("modules", []):
        raw = (module.get("business_text") or {}).get("labels")
        if not isinstance(raw, Mapping):
            continue
        clean = {
            str(key): str(value).strip()
            for key, value in raw.items()
            if str(value).strip()
        }
        if clean:
            labels_by_module[str(module.get("module_id") or "")] = clean
    return labels_by_module


def _labels_by_module() -> dict[str, dict[str, str]]:
    from .agent_host import installed_agent_host

    return dict(installed_agent_host().business_text_labels)


def _modules_by_kind(kind: str) -> dict[str, dict[str, str]]:
    wanted = str(kind or "").strip()
    return {
        module_id: labels
        for module_id, labels in _labels_by_module().items()
        if labels.get("semantic_agent_kind") == wanted
    }


def module_ids_by_kind(kind: str) -> frozenset[str]:
    """The module ids that declare this semantic agent kind."""

    return frozenset(_modules_by_kind(kind))


def label_by_module(module_id: Any, key: str, *, default: str = "") -> str:
    """One module's declared label value, keyed by module id directly."""

    labels = _labels_by_module().get(str(module_id or "").strip())
    if not labels:
        return default
    value = str(labels.get(str(key)) or "").strip()
    return value or default


def semantic_agent_names_by_kind(kind: str) -> frozenset[str]:
    """The semantic agent names every module of this kind declares."""

    return frozenset(
        labels["semantic_agent_name"]
        for labels in _modules_by_kind(kind).values()
        if labels.get("semantic_agent_name")
    )


def is_semantic_agent_of_kind(agent_name: Any, kind: str) -> bool:
    return str(agent_name or "").strip() in semantic_agent_names_by_kind(kind)


def semantic_agent_name_by_kind(kind: str) -> str:
    """The one semantic agent name declared for this kind; empty when none.

    More than one declaring module would be an ambiguous agent identity and
    fails closed.
    """

    names = sorted(semantic_agent_names_by_kind(kind))
    if len(names) > 1:
        raise ValueError(f"semantic_agent_name_ambiguous:{kind}:{names}")
    return names[0] if names else ""


def label_by_kind(kind: str, key: str, *, default: str = "") -> str:
    """One declared label value; more than one declaring module fails closed."""

    modules = _modules_by_kind(kind)
    values = {
        labels[str(key)] for labels in modules.values() if labels.get(str(key))
    }
    if len(values) > 1:
        raise ValueError(
            f"business_text_label_conflict:{kind}.{key}:{sorted(values)}"
        )
    return next(iter(values), default)


def label_list_by_kind(kind: str, key: str) -> tuple[str, ...]:
    """One declared label split on ``|``; empty when nothing is declared."""

    raw = label_by_kind(kind, key)
    return tuple(part for part in raw.split("|") if part)
