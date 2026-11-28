"""存量迁移相关请求/响应模型。"""
from __future__ import annotations

from typing import Any

from pydantic import BaseModel, Field


class MigrationBatchPayload(BaseModel):
    batch_no: str = Field(min_length=1, max_length=64)
    note: str | None = None


class MigrationResult(BaseModel):
    ok: bool
    message: str
    batch_no: str | None = None
    status: str | None = None
    lane: str | None = None
    checklist: dict[str, Any] | None = None
