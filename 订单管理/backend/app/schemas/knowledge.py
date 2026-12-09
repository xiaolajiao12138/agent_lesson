from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, field_validator

KnowledgeCategory = Literal["order", "after_sales", "refund", "shipping", "ticket"]
KnowledgeStatus = Literal["enabled", "draft"]


class KnowledgeDocResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)
    id: str
    title: str
    file_name: str
    file_size: int
    category: KnowledgeCategory
    tags: list[str]
    content: str
    status: KnowledgeStatus
    chunk_count: int
    updated_at: datetime
    updated_by: str

    @field_validator("updated_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class KnowledgeStatusUpdate(BaseModel):
    status: KnowledgeStatus
