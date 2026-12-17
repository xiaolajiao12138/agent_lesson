"""RAG 知识库管理与召回测试接口的 Pydantic Schema 定义。

【作用是什么】
约束知识库文档的分类与状态枚举、文档列表/详情序列化格式、状态切换入参以及
后台“召回测试”功能的入参和命中切片结果结构。

【类似的方法 / 替代方案】
1. 用 `StrEnum` 定义分类与状态枚举（在需要复用枚举成员名做分支判断时更顺手）；
2. 直接把 `KnowledgeDocument` 转字典返回（会暴露 `tenant_id` 且无法自动补全 SQLite 丢失的 UTC 时区）。

【为什么要用这个方法】
使用 `Literal` 类型别名（`KnowledgeCategory`、`KnowledgeStatus`）集中维护合法取值，
配合 `Field(ge=..., le=...)` 做数值边界约束与 `@field_validator` 修复 SQLite 时区，
代码极其精炼且能自动同步到 Swagger 文档枚举下拉框中。
"""

from datetime import datetime, timezone
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field, field_validator

# 知识库文档业务分类白名单（订单、售后、退款、物流、工单）
KnowledgeCategory = Literal["order", "after_sales", "refund", "shipping", "ticket"]
# 知识库文档上下线状态白名单（enabled 参与检索召回 / draft 草稿不参与召回）
KnowledgeStatus = Literal["enabled", "draft"]
KnowledgeIndexStatus = Literal["processing", "ready", "failed"]


class KnowledgeDocResult(BaseModel):
    """知识库文档详情与列表项的统一响应模型（映射 `KnowledgeDocument` ORM 模型）。

    【作用是什么】
    借助 `from_attributes=True` 直接从 SQLAlchemy 实体投影出前端展示所需的全部字段，
    并在输出前通过 `restore_utc` 补回 `updated_at` 的 UTC 时区信息。
    """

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
    index_status: KnowledgeIndexStatus = "ready"
    error_message: str | None = None
    updated_at: datetime
    updated_by: str

    @field_validator("updated_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        """为 SQLite 读取出的无时区 `updated_at` 补回 UTC 时区标记，防止浏览器解析偏移 8 小时。"""
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class KnowledgeStatusUpdate(BaseModel):
    """切换知识库文档启用/草稿状态的请求入参模型。

    【作用是什么】
    只允许提交 `KnowledgeStatus` 白名单中的合法状态，防止接口被写入任意非法状态字符串。
    """

    status: KnowledgeStatus


class KnowledgeRecallInput(BaseModel):
    """知识库后台“召回测试”接口的请求入参模型。

    【作用是什么】
    校验测试提问的长度范围（1~500 字）和期望召回切片数量 `top_k`（1~20），
    相比智能体工具的 `top_k <= 5`，后台测试放宽到 20 以便管理员观察更靠后的排序分布与切分效果。
    """

    query: str = Field(min_length=1, max_length=500, description="用户检索问题")
    # 限制top_k在1-20之间，防止一次返回几百段切片撑爆前端或后续的大模型的上下文
    top_k: int = Field(ge=1, le=20, description="切片返回数量")


class KnowledgeRecallItem(BaseModel):
    """知识库召回命中单条切片的响应模型。

    【作用是什么】
    返回命中的来源文档信息、切片序号、片段正文以及归一化到 `[0, 1]` 区间的相似度得分 `score`。
    """

    doc_id: str
    doc_title: str
    chunk_index: int
    snippet: str
    # 约定为0-1的小数，前端会用Math.round(score * 100)%展示相关度
    score: float
