from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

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


class KnowledgeRecallInput(BaseModel):
    query: str = Field(min_length=1, max_length=500, description="用户检索问题")
    # 限制tok_k在1-20之间，防止一次返回几百段切片撑爆前端或后续的大模型的上下文
    top_k: int = Field(ge=1, le=20, description="切片返回数量")


class KnowledgeRecallItem(BaseModel):
    doc_id: str
    doc_title: str
    chunk_index: int
    snippet: str
    # 约定为0-1的小数，前端会用Math.round(score * 100)%展示相关度
    score: float
