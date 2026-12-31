"""用户跨会话长期记忆、记忆开关设置与会话增量摘要 ORM 模型。

【模块作用】
定义 LangGraph 第五阶段（Memory 与上下文工程）的三张持久化业务表：
1. `UserMemory`（`agent_user_memories`）：按 `(tenant_id, user_id, memory_key)` 严格个人隔离存储结构化长期偏好，
   支持 `version` 乐观锁并发更新，作为 `SQLAlchemyMemoryStore(BaseStore)` 与记忆管理 REST 接口的单一事实来源；
2. `UserMemorySetting`（`agent_user_memory_settings`）：按个人保存长期记忆功能的开启/关闭开关，
   关闭后停止自动提取与注入但保留已存记忆记录；
3. `ConversationSummaryRecord`（`agent_conversation_summaries`）：按 `conversation_id` 保存早期历史轮次的
   增量结构化摘要及已覆盖的最后一条消息主键边界 `last_message_id`，不影响前端翻阅完整原始聊天记录。
"""

from datetime import datetime

from sqlalchemy import JSON, Boolean, DateTime, ForeignKey, Integer, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class UserMemory(Base):
    """用户跨会话长期记忆表（映射表 `agent_user_memories`）。

    【隔离与并发设计】
    - 严格个人级隔离：即使同一租户下的不同管理员（如 `admin` 与 `super`）也互不共享长期记忆；
    - 联合唯一约束 `(tenant_id, user_id, memory_key)`：保证同一用户的同一偏好键只有一条权威记录，
      重复表达相同习惯时幂等更新而非无限堆积重复数据；
    - `version` 乐观锁：防止多标签页或多会话并发修改同一条记忆时发生静默覆盖（Lost Update）。
    """

    __tablename__ = "agent_user_memories"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", "memory_key", name="uq_user_memory_tenant_user_key"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # 记忆分类：order_query_preference / ticket_query_preference / response_style / display_format / sort_preference / common_filter
    memory_type: Mapped[str] = mapped_column(String(32), index=True)
    # 记忆业务唯一键：如 order_default_status / ticket_default_status / response_style / display_format / order_sort / order_time_range
    memory_key: Mapped[str] = mapped_column(String(64))
    # 结构化记忆载荷（JSON 字典，如 {"status": "pending_payment"}）
    memory_value: Mapped[dict] = mapped_column(JSON)
    # 记忆来源：user_message（对话中用户明确授权保存） / manual（前端记忆管理中心手动新增或编辑）
    source: Mapped[str] = mapped_column(String(32))
    # 来源会话 ID（手动添加时为 None；不加级联删除外键，确保未来即使清理会话后跨会话长期记忆依然保留）
    source_conversation_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    # 乐观锁版本号，初始为 1，每次更新原子 +1
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class UserMemorySetting(Base):
    """用户个人长期记忆开关设置表（映射表 `agent_user_memory_settings`）。"""

    __tablename__ = "agent_user_memory_settings"
    __table_args__ = (
        UniqueConstraint("tenant_id", "user_id", name="uq_user_memory_setting_tenant_user"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    memory_enabled: Mapped[bool] = mapped_column(Boolean, default=True)
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))


class ConversationSummaryRecord(Base):
    """单会话早期历史增量摘要表（映射表 `agent_conversation_summaries`）。

    【核心边界设计】
    - `last_message_id`：记录当前摘要已经覆盖到的最后一条 `agent_messages.id`（自增整型主键）。
      下一次构建模型上下文时，只有 `id > last_message_id` 的消息才会作为近期原始消息进入上下文，
      从根源避免“摘要 + 原始消息”双重注入，也支撑只对新增早期轮次做增量合并摘要。
    """

    __tablename__ = "agent_conversation_summaries"
    __table_args__ = (
        UniqueConstraint("conversation_id", name="uq_conv_summary_conversation"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.id"), index=True)
    # 结构化摘要 JSON：含 summary / important_entities / pending_questions / user_constraints
    summary: Mapped[dict] = mapped_column(JSON)
    # 已纳入本摘要的最后一条 ConversationMessage.id 稳定边界
    last_message_id: Mapped[int] = mapped_column(Integer)
    # 摘要本身的估算 Token 数，方便构建上下文时快速核算预算
    token_count: Mapped[int] = mapped_column(Integer, default=0)
    # 乐观锁版本号，防止并发重复摘要或旧版本覆盖新边界
    version: Mapped[int] = mapped_column(Integer, default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)


class ConversationPausedTurn(Base):
    """用户主动暂停/继续/停止回答的运行状态表（映射表 `agent_paused_turns`）。

    【与售后人工确认 `agent_ticket_drafts` 物理隔离的原因】
    - 普通回答暂停（思考中/工具完成后/流式输出半途点击“暂停”）与售后工单草稿人工确认（`approval_required`）
      属于完全独立的两套状态机；独立建表可从根源防止“继续回答”被误当作“确认提交售后工单”。
    - 状态流转：`PAUSING` -> `PAUSED` -> `CONTINUING` -> (`PAUSED` | `COMPLETED` | `STOPPED`)。
    """

    __tablename__ = "agent_paused_turns"
    __table_args__ = (
        UniqueConstraint("conversation_id", "request_id", name="uq_paused_turn_conv_req"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    user_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    conversation_id: Mapped[str] = mapped_column(ForeignKey("agent_conversations.id"), index=True)
    # 始终绑定首次提问创建的原始 request_id，继续回答时复用该 ID，确保不会重复插入 user 消息
    request_id: Mapped[str] = mapped_column(String(64), index=True)
    # 暂停代数版本号（乐观锁）：首次暂停为 1，继续后再次暂停递增为 2，防止多标签页并发继续或过期请求重放
    pause_version: Mapped[int] = mapped_column(Integer, default=1)
    # 状态：PAUSING / PAUSED / CONTINUING / COMPLETED / STOPPED
    status: Mapped[str] = mapped_column(String(32), index=True)
    # 原始用户提问文本（供恢复上下文与前端刷新重建卡片使用）
    question: Mapped[str] = mapped_column(Text)
    # 暂停时刻已向前端展示的部分可见正文（未完成模型流在继续时整体替换该未完成片段，停止时保留为已停止文本）
    partial_text: Mapped[str] = mapped_column(Text, default="")
    # 已完成的模型-工具交互轮次数
    completed_rounds: Mapped[int] = mapped_column(Integer, default=0)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    updated_at: Mapped[datetime] = mapped_column(DateTime(timezone=True), index=True)
