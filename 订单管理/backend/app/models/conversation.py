"""智能体多轮会话持久化模型：会话标题与有序消息分开保存；content 保留模型原始消息结构。

【作用是什么】
采用经典的“主表（会话）+ 明细表（消息）”一对多关系建模：
- `Conversation`（`agent_conversations` 表）：记录会话归属、租户隔离、侧边栏标题、更新时间以及并发防重入锁 `active_request_id`；
- `ConversationMessage`（`agent_messages` 表）：按自增 `id` 严格保序记录每一轮的用户提问、助手回答及工具调用上下文。

【类似的方法 / 替代方案】
1. 单表大 JSON：把整个会话的所有消息塞进 `Conversation` 表的一个 JSON 数组字段里（写放大严重，难以按消息状态过滤或审计）；
2. NoSQL / Redis 存储会话历史（如 MongoDB 文档或 Redis List，适合超大规模高吞吐但需要额外运维组件）；
3. 仅前端 `localStorage` 保存历史（安全风险高，客户端可伪造历史回答实施提示词注入）。

【为什么要用这个方法】
1. 拆表后可分别针对“侧边栏会话列表（按 `updated_at` 排序）”和“单会话消息流（按 `conversation_id` + `id` 顺序读取）”建索引，查询高效；
2. 服务端落库真实历史并区分消息 `status`，彻底杜绝前端篡改对话历史，也便于事后复盘工具调用与排障。
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Conversation(Base):
    """智能体会话主表 ORM 模型（映射表 `agent_conversations`）。

    【作用是什么】
    代表用户侧边栏中的一个独立对话窗口，负责归属鉴权（`user_id`、`tenant_id`）、
    列表排序（`updated_at`）以及同会话并发流式请求的互斥控制（`active_request_id`）。

    【关键字段设计说明】
    - `active_request_id`：可空的字符串锁。当该会话正在进行一次大模型流式生成时写入当前 `request_id`，
      结束后清空为 `None`，防止用户在上一轮未完成时并发连点导致消息乱序或上下文错乱；
    - 类似防并发方案还有 Redis 分布式锁或数据库行锁（`SELECT ... FOR UPDATE`），但在 SQLite 场景下
      通过状态字段做乐观/应用级占用标记最轻便且不会长时间锁死整张表。
    """

    __tablename__ = "agent_conversations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 关联 users.id 并建索引，保证只能查询当前登录用户自己的会话
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # 多租户隔离键并建索引，所有查询与操作按 tenant_id 隔离不同店铺数据
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    title: Mapped[str] = mapped_column(String(100))
    # DateTime(timezone=True)：显式声明带时区时间戳（PostgreSQL 下对应 TIMESTAMPTZ；SQLite 读取时需在 Schema 补回 UTC）
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 建索引以加速侧边栏按“最近活跃时间倒序”展示会话列表
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
    active_request_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    pending_draft: Mapped[dict | None] = mapped_column(JSON(none_as_null=True), nullable=True)


class ConversationMessage(Base):
    """智能体会话消息明细表 ORM 模型（映射表 `agent_messages`）。

    【作用是什么】
    持久化单条对话记录，同时兼顾“前端展示”与“发给大模型的协议还原”两种视图：
    - `message`（`Text`）：面向前端气泡展示的纯文本摘要/回复；
    - `content`（`JSON`）：保留完整 OpenAI 消息字典（含 `role`、`content`、`tool_calls`、`tool_call_id` 等），
      供下一轮精准重建上下文或排查工具调用细节。

    【为什么主键用自增整数 `id: Mapped[int]` 而会话用字符串 ID】
    - 会话 ID 需要对外暴露给前端 URL/接口，用随机字符串（UUID 等）可避免被遍历猜测他人会话数量；
    - 消息在单会话内需要严格、稳定的先后顺序，单调自增整数主键天然保证了绝对有序，避免同一毫秒内写入的
      两条消息（例如 user 消息和紧随其后的 tool/assistant 消息）仅靠时间戳排序出现乱序。
    """

    __tablename__ = "agent_messages"

    id: Mapped[int] = mapped_column(primary_key=True, autoincrement=True)
    # 外键关联会话主表并建索引，加速拉取单个会话的完整消息列表
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.id"), index=True)
    # 关联当次 HTTP 请求的追踪编号，便于按单轮请求批量更新状态（pending → complete/failed/interrupted）
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    # 角色标识：system / user / assistant / tool
    role: Mapped[str] = mapped_column(String(16))
    # 前端展示文本，采用不限短长度的 Text 类型以容纳长回复
    message: Mapped[str] = mapped_column(Text)
    # 原始模型协议载荷（JSON 字典），完整保留结构化信息
    content: Mapped[dict] = mapped_column(JSON)
    # 消息生命周期状态（pending / complete / failed / interrupted），用于过滤脏轮次不污染后续上下文
    status: Mapped[str] = mapped_column(String(16))
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConversationTicketDraft(Base):
    """售后工单人工确认（HITL）业务决策表（映射表 “agent_ticket_draft”）。
    状态流转：PENDING -> CONFIRMING -> CONFIRMED -> CANCELLING -> CANCELLED"""

    __tablename__ = "agent_ticket_drafts"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id", name="uq_ticket_draft_conv_req"),
    )
    draft_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.id"), index=True)
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    order_id: Mapped[str] = mapped_column(String(64))
    order_no: Mapped[str] = mapped_column(String(64))
    tool_call_id: Mapped[str] = mapped_column(String(128))
    idempotency_key: Mapped[str] = mapped_column(String(128), unique=True)
    # 决策状态 PENDING / CONFIRMING / CANCELLING / CONFIRMED /CANCELLED
    status: Mapped[str] = mapped_column(String(32), index=True)
    # 初始为Agent生成的草稿描述，用户点击确认时冻结为用户最终确认的描述
    question: Mapped[str] = mapped_column(Text)
    ticket_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
