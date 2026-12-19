"""HTTP request/response shapes for the semantic Business Agent requeue API.

The requeue behaviour itself lives in ``business_agent_semantic_queue``.  Every
chain adapter wraps the same two operations — replay one pending Review's
complete persisted SourceCluster, or replay one complete source message set —
so the wire contract is declared once here and reused by each chain router.
"""

from __future__ import annotations

from pydantic import BaseModel, Field


class BusinessAgentSourceRequeueAction(BaseModel):
    message_ids: list[int] = Field(min_length=1)
    actor: str = "admin"
    reason: str = Field(min_length=1, max_length=500)


class BusinessAgentSourceRequeueOut(BaseModel):
    agent_name: str
    business_date: str
    requeued_message_ids: list[int]
    source_count: int


__all__ = [
    "BusinessAgentSourceRequeueAction",
    "BusinessAgentSourceRequeueOut",
]
