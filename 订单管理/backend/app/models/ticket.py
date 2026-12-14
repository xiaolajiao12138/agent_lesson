"""人工服务工单数据模型：关联订单可为空，金额保留在订单表中。

【作用是什么】
定义智能体“转人工”后生成的售后/审核工单表 `tickets`，内置三项企业级后端核心工程模式：
1. **幂等防重提交**：通过联合唯一约束 `uq_ticket_request(tenant_id, customer_id, idempotency_key)`
   防止网络抖动或前端双击导致重复建单；
2. **乐观锁并发控制**：通过整型 `version` 版本号防止两名管理员同时审批同一张工单时互相覆盖；
3. **审计事件轨迹**：通过 `events` JSON 数组记录工单创建、审核通过、驳回等全过程留痕。

【类似的方法 / 替代方案】
1. 幂等控制替代方案：仅用前端按钮置灰（防不住并发请求或接口重放），或依赖 Redis `SETNX` 短期去重（过期后仍可能重放）；
2. 并发审批替代方案：数据库悲观锁 `SELECT ... FOR UPDATE`（SQLite 不支持行级悲观锁，且高并发下容易拖慢吞吐）；
3. 事件日志替代方案：单独拆一张 `ticket_events` 子表（适合单工单有成百上千条流转记录的超大型系统）。

【为什么要用这个方法】
- 数据库级联合唯一约束 + `version` 乐观锁是最稳固的最终一致性兜底，无需额外中间件且完全兼容 SQLite 与 PostgreSQL；
- 关联订单 `order_id` 设计为可空外键，既能处理“无具体订单的售前/通用人工咨询”，又遵循数据库范式不冗余存储金额，
  避免订单改价后工单金额不一致。
"""

from datetime import datetime

from sqlalchemy import JSON, DateTime, ForeignKey, String, Text, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Ticket(Base):
    """人工服务/审批工单 ORM 模型（映射表 `tickets`）。

    【作用是什么】
    承载客户提交的转人工问题、审批状态机（`pending_review` / `approved` / `rejected`）、
    乐观锁版本以及流转操作日志。

    【`__table_args__` 说明】
    使用元组声明表级约束 `UniqueConstraint`：在同一租户、同一客户下，相同的 `idempotency_key`
    只能成功插入一条工单，重复请求会命中数据库唯一约束从而被业务层识别并返回已有工单。
    """

    __tablename__ = "tickets"
    __table_args__ = (
        UniqueConstraint("tenant_id", "customer_id", "idempotency_key", name="uq_ticket_request"),
    )

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # 面向人类阅读的工单编号（如 TKT-001），设全局唯一约束方便客服和客户口头/文本核对
    code: Mapped[str] = mapped_column(String(64), unique=True)
    # 可选关联订单主键：咨询通用售后规则时允许为 None；有值时由外键保证订单真实存在
    order_id: Mapped[str | None] = mapped_column(ForeignKey("orders.id"), nullable=True)
    # 提单客户外键并建索引，用于客户查看“我的工单”及越权校验
    customer_id: Mapped[str] = mapped_column(ForeignKey("users.id"), index=True)
    # 冗余提单时的客户展示名，列表展示无需每次 JOIN users 表
    customer_name: Mapped[str] = mapped_column(String(64))
    # 多租户隔离字段并建索引，限制管理员仅能审批所属租户的工单
    tenant_id: Mapped[str] = mapped_column(String(64), index=True)
    question: Mapped[str] = mapped_column(Text)
    # 审批状态机字段，新建工单默认进入待审核状态
    status: Mapped[str] = mapped_column(String(32), default="pending_review")
    # 乐观锁版本号：每次状态流转更新时校验旧版本并自增 +1，防止并发审批覆盖
    version: Mapped[int] = mapped_column(default=1)
    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
    # 审批/流转事件时间线（字典列表），记录 actor / action / note / created_at
    events: Mapped[list[dict[str, str]]] = mapped_column(JSON)
    # 客户端或服务端生成的幂等键，配合 __table_args__ 中的联合唯一约束防重复建单
    idempotency_key: Mapped[str] = mapped_column(String(128))
