from enum import StrEnum
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class orderstatus(StrEnum):
    pending_payment = "待付款"
    paid = "待发货"
    shipped = "已发货"
    completed = "已完成"
    cancelled = "已取消"


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: str | int = Field(description="订单号", min_length=1, max_length=16)
    status: str = Field(description="订单状态")


class OrderResult(BaseModel):
    id: str
    order: str
    username: str
    role: Literal["customer", "admin"]
    money: str
    status: orderstatus
