from __future__ import annotations

import re


_BUNDLE_NAME_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,95}$")


def validate_agent_bundle_name(value: str | None, *, default: str | None = None) -> str:
    """Return a safe single-directory bundle slug.

    Bundle names are passed both to local ``Path`` joins and subprocess build
    scripts.  Keeping the contract to one slug blocks absolute paths, parent
    traversal, separators, shell-like whitespace, and ambiguous ``..`` names.
    """

    raw_candidate = str(value or default or "")
    candidate = raw_candidate.strip()
    if not candidate:
        raise ValueError("bundle_name 不能为空")
    if raw_candidate != candidate or ".." in candidate or not _BUNDLE_NAME_RE.fullmatch(candidate):
        raise ValueError("bundle_name 只能是 1-96 位字母、数字、点、下划线或短横线，且不能包含路径")
    return candidate
