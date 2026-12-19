from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class SemanticQueryIn(BaseModel):
    entity: str | None = None
    metrics: list[str] = []
    filters: dict[str, Any] = {}
    question: str | None = None
    limit: int = Field(default=20, ge=1, le=50)


class SemanticPayloadOut(BaseModel):
    status: str
    summary: dict[str, Any] = {}
    contracts: list[dict[str, Any]] = []
    frontend_routes: list[str] = []
    api_routes: list[str] = []
    rows: list[dict[str, Any]] = []
    detail_rows: list[dict[str, Any]] = []
    sources: list[str] = []
    tool: str | None = None
    entity: str | None = None
    message: str | None = None
    rule: str | None = None
