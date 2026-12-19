"""通用分页模型."""

from typing import Any, Generic, TypeVar

from pydantic import BaseModel, Field

T = TypeVar("T")


class PaginatedResponse(BaseModel, Generic[T]):
    """统一分页返回格式."""

    items: list[T]
    total: int
    page: int
    page_size: int
    summary: dict[str, Any] = Field(default_factory=dict)
