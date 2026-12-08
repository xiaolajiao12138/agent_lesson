from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

ChatText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ChatMessage(BaseModel):
    model_config = ConfigDict(extra="forbid")

    role: Literal["user", "assistant"]
    content: ChatText


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: ChatText
    history: list[ChatMessage] = Field(default_factory=list, max_length=10)
    conversation_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class AgentResult(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: Literal["answer", "transfer"]
    message: ChatText
    order_id: str | None = None
    conversation_id: str | None = None
    title: str | None = None


class StreamAnswerMetadata(BaseModel):
    model_config = ConfigDict(extra="forbid")

    route: Literal["answer", "transfer"]
    order_id: str | None = None


class ConversationSummary(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    title: str
    created_at: datetime
    updated_at: datetime

    @field_validator("created_at", "updated_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class SavedChatMessage(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: Literal["system", "user", "assistant", "tool"]
    message: str
    content: dict
    status: Literal["pending", "complete", "failed", "interrupted"]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class ConversationDetail(ConversationSummary):
    messages: list[SavedChatMessage]


class DashorderArgs(BaseModel):
    """订单查询工具的入参；用户身份由后端登录信息决定。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    order_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description=(
            "用户提供的订单号或订单 ID，不是用户的问题原文。"
            "未提供具体订单时传 null，查询当前登录用户的订单；不要猜测订单号。"
        ),
        examples=["NO-001", "order-id-001"],
    )


class DashaapproveArgs(BaseModel):
    """工单查询工具的入参；用户身份由后端登录信息决定。"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)

    ticket_ref: str | None = Field(
        default=None,
        min_length=1,
        max_length=64,
        description=(
            "用户提供的工单编号或工单 ID，不是用户的问题原文。"
            "未提供具体工单时传 null，查询当前登录用户的工单；不要猜测工单编号。"
        ),
        examples=["TKT-001", "ticket-id-001"],
    )


class agentticketsInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: (
        Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=64)] | None
    ) = Field(default=None, description="关联订单的主键 ID；可不关联订单")
    question: ChatText = Field(description="用户的问题描述")


class TicketEventResult(BaseModel):
    actor: str
    action: str
    note: str
    created_at: datetime


class agentticketsResult(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: str
    code: str
    order_id: str | None
    customer_id: str
    customer_name: str
    question: str
    status: Literal["pending_review", "approved", "rejected"]
    version: int
    created_at: datetime
    events: list[TicketEventResult]

    @field_validator("created_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        # 创建时间统一按 UTC 写入；SQLite 读取 DateTime 时不会保留 tzinfo。
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class approveInput(BaseModel):
    reject_reason: str = Field(description="驳回原因")
    ticket_id: str = Field(description="工单 ID")
    tenant_id: str = Field(description="租户 ID")
    version: int = Field(description="工单版本号")
