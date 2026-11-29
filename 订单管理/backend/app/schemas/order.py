from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    order: str | int = Field(description="订单号", min_length=1, max_length=16)
    id: str | int = Field(description="订单ID", min_length=1)


class OrderResult(BaseModel):
    id: str
    order: str
    username: str
    role: Literal["customer", "admin"]
    money: str
