"""Attendance provider for the generic on-duty supervisor policy slots."""

from __future__ import annotations

from backend.modules.platform.operations.public import (
    SupervisorBotPolicy,
    SupervisorPolicyContribution,
)

def supervisor_policy_contribution() -> SupervisorPolicyContribution:
    from .owner import MODULE_ID
    from .public import build_morning_attendance_brief_result, module_is_enabled

    return SupervisorPolicyContribution(
        module_id=MODULE_ID,
        bot=SupervisorBotPolicy(
            build_morning_attendance_brief_result=build_morning_attendance_brief_result,
            attendance_module_is_enabled=module_is_enabled,
        ),
    )
