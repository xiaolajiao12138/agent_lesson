from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class orderstatus(StrEnum):
    pending_payment = "待付款"
    paid = "待发货"
    shipped = "已发货"
    completed = "已完成"
    cancelled = "已取消"


class OrderInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    # 不传或传空字符串时，查询当前账号全部订单；订单号用字符串保留前导零。
    order: str = Field(default="", description="订单号，可选", max_length=16)
    status: str = Field(default="", description="订单状态，可选", max_length=32)
    page: int = Field(description="订单页", default=1)
    page_size: int = Field(description="订单页码数", default=10)
    money: str = Field(description="订单金额", default=0)


class OrderUpdateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    id: str = Field(description="数据ID")
    money: str = Field(description="订单金额", default=0)
    status: str = Field(description="订单状态", max_length=32)


class OrderResult(BaseModel):
    item: list
    total: int
    page: int
    page_size: int
