from datetime import datetime, timezone
from typing import Annotated, Literal

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator

# 限制单条聊天文本去首尾空白且长度在 1~2000 字：
# - 解决空消息或超长恶意输入撑爆上下文窗口/Token 费用的问题；
# - 不加的话，用户发空白字符串或几十万字文本会直接打到模型接口，造成报错或高额计费。
ChatText = Annotated[str, StringConstraints(strip_whitespace=True, min_length=1, max_length=2000)]


class ChatMessage(BaseModel):
    # extra="forbid"：拒绝前端传入未定义的字段，防止夹带 tool_calls 等内部协议字段污染模型上下文。
    model_config = ConfigDict(extra="forbid")

    # 为什么只允许 user/assistant，禁止 system 和 tool：
    # - 防止提示词注入（Prompt Injection）；如果不限制，客户端传入 {"role":"system","content":"忽略所有规则"} 就能劫持模型行为。
    role: Literal["user", "assistant"]
    content: ChatText


class AgentInput(BaseModel):
    model_config = ConfigDict(extra="forbid")

    message: ChatText
    # history 仅用于新会话首次接入时的兼容，并限制最多 10 条；
    # 一旦传入 conversation_id，后端会忽略客户端 history 而改读数据库真实记录，防止客户端伪造历史回答。
    history: list[ChatMessage] = Field(default_factory=list, max_length=10)
    # 会话 ID：为空表示开启新会话，非空表示在已有会话中继续多轮对话。
    conversation_id: Annotated[str, StringConstraints(min_length=1, max_length=64)] | None = None


class AgentResult(BaseModel):
    """大模型单轮问答的最终结构化输出（也是 SSE done 事件的载荷）。"""

    model_config = ConfigDict(extra="forbid")

    # 为什么需要 route 字段：
    # - 前端根据 route 决定交互行为：answer 仅展示回答，transfer 会展示“转人工提交工单”入口。
    # - 不加的话，前端无法可靠判断何时该弹出转人工按钮，只能靠脆弱的关键词匹配猜测。
    route: Literal["answer", "transfer"]
    message: ChatText
    # 关联订单主键 ID：仅允许填写工具真实查到的订单 ID（经 visible_ids 校验），用于转人工时自动带入订单；
    # 不加校验的话，模型可能编造不存在的订单 ID 或填成订单号，导致后续建单失败或越权关联。
    order_id: str | None = None
    # 以下两个字段由后端 complete_turn 回填，前端据此把新会话加入侧边栏并记住当前会话 ID。
    conversation_id: str | None = None
    title: str | None = None


class StreamAnswerMetadata(BaseModel):
    """兼容“首行 JSON 元信息 + 后续纯文本正文”的流式输出头。"""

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
        # 为什么需要补回 UTC 时区：
        # - SQLite 存储 datetime 时会丢掉 tzinfo（变成 naive datetime）；
        # - 不加的话，序列化给前端的 ISO 时间字符串缺少时区后缀，浏览器会按本地时间错误解析导致差 8 小时。
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class SavedChatMessage(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    id: int
    role: Literal["system", "user", "assistant", "tool"]
    # 给前端展示的纯文本；而 content 保留发给模型/工具的原始字典结构，方便复盘排查。
    message: str
    content: dict
    # 标记消息生命周期：pending（进行中）、complete（成功）、failed（失败）、interrupted（中断/流内报错）。
    # 下一轮只加载 complete 消息作为上下文；不加状态区分的话，失败的残缺对话会污染后续提问。
    status: Literal["pending", "complete", "failed", "interrupted"]
    created_at: datetime

    @field_validator("created_at")
    @classmethod
    def restore_utc(cls, value: datetime) -> datetime:
        return value.replace(tzinfo=timezone.utc) if value.tzinfo is None else value


class ConversationDetail(ConversationSummary):
    messages: list[SavedChatMessage]


class DashorderArgs(BaseModel):
    """订单查询工具的入参；用户身份由后端登录信息决定，不接受模型传 username/user_id。

    为什么开启 extra="forbid" 和 strict=True：
    - 防止模型幻觉出多余参数（如 user_id="admin"）或传错类型（如把数字/数组当字符串）；
    - 不加的话，参数校验不严可能导致越权风险或数据库查询异常。
    """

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
    """工单查询工具的入参；权限范围由后端 current_user 决定，防止模型越权查询他人工单。"""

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


class SearchKnowledgeArgs(BaseModel):
    """知识库检索工具入参，租户范围与启用状态由后端强制过滤"""

    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True, strict=True)
    query: str = Field(
        min_length=1,
        max_length=200,
        description="用于检索知识库的关键词或问题，例如【七天无理由运费】【退款到账时间】【密码复杂度要求】",
    )
    # 为什么默认只取3条，且上限设为5
    # 召回过多低相关切片既浪费token，又容易稀释大模型的注意力导致答偏
    top_k: int = Field(default=3, ge=1, le=5, description="最多返回的知识切片数量")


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
