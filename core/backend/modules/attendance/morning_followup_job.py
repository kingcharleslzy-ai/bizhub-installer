"""Formal entrypoint of the ``attendance.morning-followup`` job.

The attendance module owns the job registration; the orchestration itself
(already-sent history check, ClawBot send, push-state locking) stays in the
on-duty bot hub, which is ``platform.operations`` code.  This wrapper only
forwards, so the hub keeps a single formal Owner.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any


async def ensure_morning_attendance_followup(
    *,
    recipient: dict[str, Any],
    account: dict[str, Any] | None,
    due_at: datetime,
) -> None:
    from backend.modules.platform.operations.public import (
        _ensure_morning_attendance_followup,
    )

    await _ensure_morning_attendance_followup(
        recipient=recipient,
        account=account,
        due_at=due_at,
    )
