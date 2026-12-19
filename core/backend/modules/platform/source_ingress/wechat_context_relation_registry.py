"""Versioned, validated owner-confirmed WeChat presentation relations."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

from backend.kernel.runtime.public import repository_root
from backend.modules.platform.agent_runtime.public import CONTEXT_GROUP_ROLES


RELATION_SCHEMA_VERSION = "wechat_confirmed_context_relations.v1"
RELATION_RESOURCE = (
    repository_root()
    / "backend"
    / "contracts"
    / "wechat_confirmed_context_relations.v1.json"
)


class WechatContextRelationRegistryError(RuntimeError):
    """A malformed owner-confirmed relation resource must fail closed."""


def load_confirmed_context_relations(
    path: Path = RELATION_RESOURCE,
) -> dict[str, dict[str, Any]]:
    try:
        payload = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise WechatContextRelationRegistryError(
            f"wechat_context_relation_resource_unavailable:{path}"
        ) from exc
    if (
        not isinstance(payload, dict)
        or payload.get("schema_version") != RELATION_SCHEMA_VERSION
        or not isinstance(payload.get("relations"), list)
    ):
        raise WechatContextRelationRegistryError(
            "wechat_context_relation_resource_invalid"
        )
    result: dict[str, dict[str, Any]] = {}
    source_owner: dict[str, str] = {}
    for raw_relation in payload["relations"]:
        if not isinstance(raw_relation, dict):
            raise WechatContextRelationRegistryError(
                "wechat_context_relation_not_object"
            )
        cluster_id = str(raw_relation.get("cluster_id") or "").strip()
        authority = str(raw_relation.get("authority") or "").strip()
        logic_summary = str(
            raw_relation.get("logic_summary") or ""
        ).strip()
        steps = [
            dict(step)
            for step in raw_relation.get("steps") or []
            if isinstance(step, dict)
        ]
        if (
            not cluster_id
            or cluster_id in result
            or authority != "business_owner_confirmed"
            or not logic_summary
            or len(steps) < 2
        ):
            raise WechatContextRelationRegistryError(
                f"wechat_context_relation_invalid:{cluster_id}"
            )
        seen_sources: set[str] = set()
        normalized_steps: list[dict[str, str]] = []
        for step in steps:
            source_ref = str(step.get("source_ref") or "").strip()
            role = str(step.get("role") or "").strip()
            reason = str(step.get("reason") or "").strip()
            if (
                not source_ref.startswith("wechat:")
                or not source_ref.removeprefix("wechat:").isdigit()
                or source_ref in seen_sources
                or role not in CONTEXT_GROUP_ROLES
                or not reason
            ):
                raise WechatContextRelationRegistryError(
                    f"wechat_context_relation_step_invalid:{cluster_id}"
                )
            previous = source_owner.get(source_ref)
            if previous is not None and previous != cluster_id:
                raise WechatContextRelationRegistryError(
                    f"wechat_context_relation_source_conflict:{source_ref}"
                )
            source_owner[source_ref] = cluster_id
            seen_sources.add(source_ref)
            normalized_steps.append(
                {
                    "source_ref": source_ref,
                    "role": role,
                    "reason": reason,
                }
            )
        result[cluster_id] = {
            "authority": authority,
            "logic_summary": logic_summary,
            "steps": normalized_steps,
        }
    return result


WECHAT_CONFIRMED_CONTEXT_OVERRIDES = load_confirmed_context_relations()
