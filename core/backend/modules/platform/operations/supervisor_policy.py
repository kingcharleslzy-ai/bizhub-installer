"""Assemble the on-duty supervisor policy slots only from enabled Manifest modules.

This is a projection, not a second business rule.  The on-duty hubs
(``supervisor_service`` chat and ``clawbot_supervisor_service``) are
``platform.operations`` code, so they must not import customer
modules.  Each
enabled module contributes its own readers, builders and rule texts through the
``operations.supervisor_policy.<module_id>`` capability; the platform shell only
assembles exactly one provider per named slot and fails closed otherwise.
"""

from __future__ import annotations

from dataclasses import dataclass, field, fields
from typing import Any



class _RequiredSlots:
    def require(self, slot: str) -> Any:
        value = getattr(self, slot)
        if value is None:
            group = "chat" if isinstance(self, SupervisorChatPolicy) else "bot"
            raise ValueError(f"supervisor_policy_slot_missing:{group}.{slot}")
        return value


@dataclass
class SupervisorChatPolicy(_RequiredSlots):
    """Selected business readers and descriptions; absent modules add nothing."""

    db_readonly_lookup: Any = None
    build_growth_daily_image_digest: Any = None
    page_keywords: dict[str, tuple[str, ...]] = field(default_factory=dict)
    domain_digests: dict[str, Any] = field(default_factory=dict)
    business_instructions: tuple[str, ...] = ()
    # Learned page wordings: the enabled master-data Owner's typed read/write of
    # ``director_view`` name aliases (lookup/current/record/repoint/touch).
    view_aliases: Any = None

    def require_digest(self, domain: str) -> Any:
        try:
            return self.domain_digests[domain]
        except KeyError as exc:
            raise ValueError(f"supervisor_policy_slot_missing:chat.domain_digests.{domain}") from exc


@dataclass
class SupervisorBotPolicy(_RequiredSlots):
    """Actual scheduled report consumers require their own provider."""

    build_supervisor_daily_report: Any = None
    morning_brief_policy: Any = None
    build_supervisor_morning_brief: Any = None
    build_morning_attendance_brief_result: Any = None
    attendance_module_is_enabled: Any = None
    build_company_operations_context: Any = None


@dataclass(frozen=True)
class SupervisorPolicyContribution:
    module_id: str
    chat: SupervisorChatPolicy = field(default_factory=SupervisorChatPolicy)
    bot: SupervisorBotPolicy = field(default_factory=SupervisorBotPolicy)


@dataclass(frozen=True)
class SupervisorPolicy:
    chat: SupervisorChatPolicy
    bot: SupervisorBotPolicy


_POLICY_GROUPS = ("chat", "bot")


def assemble_supervisor_policy(registry: Any) -> SupervisorPolicy:
    """Resolve supervisor-policy providers through this Registry, fail-closed."""
    assembled: dict[str, Any] = {
        "chat": SupervisorChatPolicy(),
        "bot": SupervisorBotPolicy(),
    }
    for module in registry.payload.get("modules", []):
        module_id = module["module_id"]
        capability = f"operations.supervisor_policy.{module_id}"
        if capability not in (module.get("capabilities") or {}).get("provides", []):
            continue
        contribution = registry.resolve_capability(
            capability, "supervisor_policy_contribution"
        )()
        if (
            not isinstance(contribution, SupervisorPolicyContribution)
            or contribution.module_id != module_id
        ):
            raise ValueError(f"supervisor_policy_provider_mismatch:{module_id}")
        for group in _POLICY_GROUPS:
            offered = getattr(contribution, group)
            target = assembled[group]
            for slot in fields(target):
                value = getattr(offered, slot.name, None)
                if slot.name in {"page_keywords", "domain_digests"}:
                    for key, item in value.items():
                        if key in getattr(target, slot.name):
                            raise ValueError(f"supervisor_policy_slot_duplicate:{group}.{slot.name}.{key}")
                        getattr(target, slot.name)[key] = item
                elif slot.name == "business_instructions":
                    setattr(target, slot.name, tuple(dict.fromkeys((*getattr(target, slot.name), *value))))
                elif value is not None:
                    if getattr(target, slot.name) is not None:
                        raise ValueError(f"supervisor_policy_slot_duplicate:{group}.{slot.name}")
                    setattr(target, slot.name, value)
    return SupervisorPolicy(chat=assembled["chat"], bot=assembled["bot"])


_SUPERVISOR_POLICY: SupervisorPolicy | None = None
_SUPERVISOR_HOST: Any = None


def supervisor_policy() -> SupervisorPolicy:
    global _SUPERVISOR_POLICY, _SUPERVISOR_HOST
    from backend.modules.platform.agent_runtime.public import installed_agent_host

    host = installed_agent_host()
    if _SUPERVISOR_POLICY is None or _SUPERVISOR_HOST is not host:
        _SUPERVISOR_POLICY = assemble_supervisor_policy(host.registry)
        _SUPERVISOR_HOST = host
    return _SUPERVISOR_POLICY


def reset_supervisor_policy_cache() -> None:
    global _SUPERVISOR_POLICY, _SUPERVISOR_HOST
    _SUPERVISOR_POLICY = None
    _SUPERVISOR_HOST = None
