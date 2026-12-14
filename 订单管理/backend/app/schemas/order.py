"""订单业务枚举与请求/响应 Pydantic Schema 定义。

【作用是什么】
集中定义订单状态中文枚举 `orderstatus`、订单查询/创建入参 `OrderInput`、
订单更新入参 `OrderUpdateInput` 以及分页列表响应 `OrderResult`。

【类似的方法 / 替代方案】
1. 用 `class OrderStatus(str, Enum)`（Python 3.11 之前的经典写法）或 `Literal["待付款", ...]` 替代 `StrEnum`；
2. 将“查询分页参数”与“创建订单请求体”拆分成独立的 `OrderQuery` 与 `OrderCreateInput`，并为 `OrderResult` 引入泛型 `PageResult[T]`。

【为什么要用这个方法】
1. Python 3.11+ 新增的 `enum.StrEnum` 同时兼具“枚举语义”和“原生 `str` 子类”特性，序列化为 JSON、
   拼接字符串或直接与数据库文本比对时无需反复写 `.value`，比普通 `Enum` 简洁很多；
2. 请求模型均开启 `ConfigDict(extra="forbid")`，能第一时间拦截前端多传或拼错的字段名。
"""

from enum import StrEnum

from pydantic import BaseModel, ConfigDict, Field


class orderstatus(StrEnum):
    """订单流转状态字符串枚举。

    【作用是什么】
    统一维护系统认可的五种订单状态中文展示文案，避免在路由和业务代码里散落魔法字符串。

    【类似的方法 / 替代方案】
    - `Literal["待付款", "待发货", "已发货", "已完成", "已取消"]`（适合纯类型校验，但无法像枚举一样遍历所有状态值或引用 `orderstatus.paid`）；
    - 普通 `Enum`（序列化或打印时默认得到 `orderstatus.paid` 而非 `"待发货"`）。
    """

    pending_payment = "待付款"
    paid = "待发货"
    shipped = "已发货"
    completed = "已完成"
    cancelled = "已取消"


class OrderInput(BaseModel):
    """订单查询/提交通用入参模型。

    【作用是什么】
    承载订单号过滤、状态过滤、分页参数（`page` / `page_size`）及金额字段，
    并通过 `extra="forbid"` 拒绝未定义的额外输入字段。
    """

    model_config = ConfigDict(extra="forbid")
    # 不传或传空字符串时，查询当前账号全部订单；订单号用字符串保留前导零。
    order: str = Field(default="", description="订单号，可选", max_length=16)
    status: str = Field(default="", description="订单状态，可选", max_length=32)
    page: int = Field(description="订单页", default=1)
    page_size: int = Field(description="订单页码数", default=10)
    money: str = Field(description="订单金额", default=0)


class OrderUpdateInput(BaseModel):
    """订单修改请求入参模型。

    【作用是什么】
    根据订单主键 `id` 更新订单金额与流转状态，同样禁止未知多余字段防止误改归属用户等不可变列。
    """

    model_config = ConfigDict(extra="forbid")
    id: str = Field(description="数据ID")
    money: str = Field(description="订单金额", default=0)
    status: str = Field(description="订单状态", max_length=32)


class OrderResult(BaseModel):
    """订单分页列表响应模型。

    【作用是什么】
    封装当前页订单列表 `item`、总记录数 `total`、当前页码 `page` 与每页条数 `page_size`，
    供前端分页表格组件直接计算总页数并渲染数据。
    """

    item: list
    total: int
    page: int
    page_size: int
