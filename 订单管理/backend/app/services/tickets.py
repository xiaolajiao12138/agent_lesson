"""人工工单业务服务：负责工单归属校验、幂等创建、多租户查询及乐观锁并发审批；身份信息只从登录用户获取。

【模块作用】
- 实现客服“转人工”闭环的核心状态机与数据一致性保障：
  - 工单状态流转：`pending_review`（待审批） -> `approved`（已通过） / `rejected`（已拒绝）；
  - 权限边界：`customer` 仅能提交和查看自己的工单，`admin` 可查看并审批本租户全部工单；
  - 审计追踪：通过 `Ticket.events` JSON 事件列表记录每一次创建与审批流转的 `actor / action / note / created_at`。

【核心并发与架构模式对比（类似方法 / 替代方案）】
1. 写接口防重（幂等性）：
   - 替代方案：Redis 幂等缓存（带 TTL）或分布式锁。
   - 本项目方案：前置查表 + 数据库联合唯一约束 `(tenant_id, customer_id, idempotency_key)` + 捕获 `IntegrityError` 回放，
     零外部中间件依赖，即便并发请求同时穿过前置查询也能由数据库唯一索引兜底。
2. 并发审批防覆盖：
   - 替代方案：数据库悲观锁 `SELECT ... FOR UPDATE`（MySQL/PostgreSQL 常用，但 SQLite 不支持行级悲观锁，锁表开销大）
     或 Redis 分布式锁。
   - 本项目方案：乐观锁（Optimistic Locking，基于 `version` 版本号与前置状态 `pending_review` 做原子条件 `UPDATE`），
     无锁等待、完全兼容 SQLite，冲突时明确返回 HTTP 409 提示刷新。
"""

from datetime import datetime, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session

from ..models.order import Order
from ..models.ticket import Ticket
from ..models.user import User
from ..schemas.agent import agentticketsInput


def check_role(user: User) -> None:
    """校验用户角色是否在允许访问工单模块的白名单内。

    【类似的方法 / 替代方案】
    - 复杂权限系统通常使用 RBAC 权限表、Casbin 策略引擎或 FastAPI 依赖工厂 `Depends(require_roles(...))`；
    - 本项目只有 `customer` 与 `admin` 两类角色，在服务层做白名单函数校验直观可靠，即使非 HTTP 场景（如 Agent 工具调用）复用服务也不会绕过鉴权。
    """
    if user.role not in {"customer", "admin"}:
        raise HTTPException(status_code=403, detail="当前身份无权访问工单")


def replay_ticket(ticket: Ticket, payload: agentticketsInput) -> Ticket:
    """幂等命中回放校验：判断重复的 `Idempotency-Key` 是安全重试还是参数冲突误用。

    【作用是什么】
    - 如果同一 `Idempotency-Key` 对应的 `question` 与 `order_id` 完全一致，说明是网络超时重试，直接回放原工单（返回 200）；
    - 如果内容不同却复用了同一个提交编号，说明客户端未刷新幂等键，抛出 409 阻止静默返回错误工单。

    【类似的方法 / 替代方案】
    - 字段很多时，业界常对规范化请求体计算 SHA-256 摘要（`request_hash`）存入表里直接比对哈希值；
      这里只有两个业务字段，直接精确比对字段更易读且无需额外哈希列。
    """
    if ticket.question != payload.question or ticket.order_id != payload.order_id:
        raise HTTPException(status_code=409, detail="此提交编号已用于其他内容，请重新提交")
    return ticket


def create_ticket(
    session: Session, user: User, payload: agentticketsInput, idempotency_key: str
) -> Ticket:
    """幂等创建人工工单：校验角色 -> 幂等快路径查重 -> 订单归属校验 -> 事务写入 + 并发冲突兜底。

    【作用是什么】
    - 为客户或管理员创建一条 `pending_review`（`version=1`）状态的工单，并自动写入首条 `created` 审计事件。
    - 即使前端因弱网连续重试两次或并发发送两次带相同 `Idempotency-Key` 的请求，也能保证数据库最终严格只生成一条工单。

    【为什么既要前置查询 `previous`，又要 `try ... except IntegrityError`】
    - 前置查询（Fast Path）能拦截 99% 的顺序重试，避免无意义的写入与自增/异常开销；
    - 但在毫秒级真并发下，两个请求可能同时查到 `previous is None`（经典 TOCTOU 竞态窗口），
      此时必须依赖数据库唯一约束抛出 `IntegrityError`，回滚后再查一次回放，才能做到 100% 线程/进程安全。
    """
    check_role(user)
    # 幂等键按 (tenant_id, customer_id, idempotency_key) 隔离，避免不同租户或不同用户之间相互碰撞。
    replay_query = select(Ticket).where(
        Ticket.tenant_id == user.tenant_id,
        Ticket.customer_id == user.id,
        Ticket.idempotency_key == idempotency_key,
    )
    previous = session.scalars(replay_query).one_or_none()
    if previous is not None:
        return replay_ticket(previous, payload)

    # 若工单关联了具体订单，必须联表校验该订单存在且在当前用户权限范围内（防越权把他人订单挂到自己的工单上）。
    if payload.order_id is not None:
        order_query = (
            select(Order)
            .join(User, User.username == Order.username)
            .where(Order.id == payload.order_id, User.tenant_id == user.tenant_id)
        )
        # 普通客户只能关联自己的订单；管理员可以关联本租户下任意客户的订单。
        if user.role != "admin":
            order_query = order_query.where(Order.username == user.username)
        if session.scalars(order_query).one_or_none() is None:
            raise HTTPException(status_code=404, detail="订单不存在或无权访问")

    created_at = datetime.now(timezone.utc)
    ticket_id = uuid4().hex
    ticket = Ticket(
        id=ticket_id,
        code=f"TKT-{ticket_id.upper()}",
        order_id=payload.order_id,
        customer_id=user.id,
        customer_name=user.name,
        tenant_id=user.tenant_id,
        question=payload.question,
        status="pending_review",
        # 乐观锁初始版本号为 1，后续每次审批状态变更都会原子 +1。
        version=1,
        created_at=created_at,
        # 轻量级审计事件流（直接存 JSON 列表，替代方案是建独立的 ticket_events 关联表；轻量项目存单表读取零 JOIN 更简洁）。
        events=[
            {
                "actor": user.name,
                "action": "created",
                "note": "客户提交人工服务申请",
                "created_at": created_at.isoformat(),
            }
        ],
        idempotency_key=idempotency_key,
    )
    try:
        session.add(ticket)
        # 认证查询已经自动开启事务；提交工单和初始事件时共用这个事务。
        session.commit()
    except IntegrityError:
        session.rollback()
        # 并发提交可能都通过了前置查询，数据库唯一约束保证最终只写入一条。
        previous = session.scalars(replay_query).one_or_none()
        if previous is None:
            raise
        return replay_ticket(previous, payload)
    return ticket


def visible_tickets(user: User):
    """构造当前登录用户可见工单的基础 SQLAlchemy 查询（多租户 + 角色行级隔离 Scope）。

    【作用是什么】
    - 把“本租户可见 + 非管理员仅看自己提交”的数据权限规则收敛到一个可复用的查询构造器中，
      供 `list_tickets` 与 `read_ticket` 共同调用，避免各处手写 `where` 条件出现遗漏导致越权漏洞。

    【类似的方法 / 替代方案】
    - 在大型项目中也常用数据库原生行级安全策略（PostgreSQL RLS）或 SQLAlchemy 全局 Session 事件钩子自动注入租户过滤；
      SQLite 无原生 RLS，用显式 Scope 函数组合是最清晰、零魔法的安全做法。
    """
    check_role(user)
    query = select(Ticket).where(Ticket.tenant_id == user.tenant_id)
    if user.role != "admin":
        query = query.where(Ticket.customer_id == user.id)
    return query


def list_tickets(
    session: Session,
    user: User,
    ticket_id: str | None = None,
    status: str | None = None,
) -> list[Ticket]:
    """按可见权限范围、可选工单号模糊关键字与工单状态筛选工单列表。

    【关键细节说明】
    - `icontains(clean_ticket_id, autoescape=True)`：
      `autoescape=True` 会自动转义用户输入中的 `%` 和 `_` 等 SQL LIKE 通配符，
      防止用户输入 `%` 时把所有工单全量扫出来或触发意外模糊匹配。
    - 排序采用 `created_at.desc(), Ticket.id`：加入主键作为二级排序，保证同时间戳记录顺序稳定。
    """
    query = visible_tickets(user)
    clean_ticket_id = ticket_id.strip() if ticket_id else ""
    clean_status = status.strip() if status else ""
    if clean_ticket_id:
        query = query.where(
            or_(
                Ticket.id.icontains(clean_ticket_id, autoescape=True),
                Ticket.code.icontains(clean_ticket_id, autoescape=True),
            )
        )
    if clean_status:
        query = query.where(Ticket.status == clean_status)
    return list(session.scalars(query.order_by(Ticket.created_at.desc(), Ticket.id)).all())


def read_ticket(session: Session, user: User, ticket_id: str) -> Ticket | None:
    """在当前用户可见范围内，支持按工单主键 `id` 或可读编号 `code` 精确查询单条工单。"""
    clean_ticket_id = ticket_id.strip()
    if not clean_ticket_id:
        return None
    return session.scalars(
        visible_tickets(user).where(
            or_(Ticket.id == clean_ticket_id, Ticket.code == clean_ticket_id)
        )
    ).one_or_none()


def approve_ticket(
    session: Session,
    ticket_id: str,
    approved: bool,
    reject_reason: str | None,
    user: User,
    expected_version: int,
) -> Ticket:
    """管理员审批工单（基于乐观锁与状态机前置条件防并发重复审批）；拒绝时必须提供理由。

    【作用是什么】
    - 执行工单状态机流转：`pending_review` -> `approved` 或 `rejected`，追加审批审计事件并递增版本号 `version`。

    【并发控制详解（为什么使用乐观锁条件 UPDATE 而不是悲观锁 `SELECT ... FOR UPDATE`）】
    1. 悲观锁（`FOR UPDATE`）：读取时就锁住行直到审批提交，但 SQLite 不支持行级 `FOR UPDATE`（只有全库级写锁），
       且前端审批页面从打开详情到点击确认可能耗时几分钟，绝对不能跨 HTTP 请求持数据库锁。
    2. 乐观锁（Optimistic Locking / CAS，本函数采用）：
       - 前端拉取工单时拿到当前 `version`（例如 1），提交审批时作为 `expected_version` 传回；
       - 执行单条原子 SQL：`UPDATE tickets SET status=..., events=..., version=version+1
         WHERE id=? AND tenant_id=? AND status='pending_review' AND version=expected_version`；
       - 如果两名管理员同时看到 version=1 并同时点击审批，数据库原子性保证只有第一个人的 `rowcount == 1`，
         第二个人执行时 `status` 已变更且 `version` 已变成 2，必然命中 `rowcount == 0`，安全回滚并收到 HTTP 409 提示刷新。

    【前置查询的意义】
    - 虽然最终并发安全由原子 `UPDATE` 保证，但前面先 `SELECT` 一次可以区分 403（非管理员）、404（不存在）和
      409（早已审批过）给出精准的业务错误提示，同时读取旧 `events` 用于拼接新事件。
    """
    print(ticket_id, "测试")
    # 生成sql语句
    ticket_query = select(Ticket).where(Ticket.id == ticket_id, Ticket.tenant_id == user.tenant_id)
    # 数据库中找到这个工单
    ticket = session.scalars(ticket_query).one_or_none()
    # 只允许管理员审批工单，客户无权审批。
    if user.role != "admin":
        raise HTTPException(status_code=403, detail="当前身份无权审批工单")
    if ticket is None:
        raise HTTPException(status_code=404, detail="工单不存在")
    if ticket.status != "pending_review":
        raise HTTPException(status_code=409, detail="工单已审批，无法重复审批")
    new_status = "approved" if approved else "rejected"
    new_event = {
        "actor": user.name,
        "action": new_status,
        "note": "工单审批通过" if approved else f"工单审批拒绝，原因：{reject_reason}",
        "created_at": datetime.now(timezone.utc).isoformat(),
    }
    # 构造新列表而不是原地 ticket.events.append(...)：
    # 1. 避免修改未提交前的旧对象状态；2. 在 SQLAlchemy JSON 列中，重新赋新列表可确保变更被可靠序列化写入。
    new_events = [*(ticket.events or []), new_event]
    updated = session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.tenant_id == user.tenant_id,
            # 双重防线：同时校验状态仍为待审批且版本号匹配预期值（CAS 乐观锁）。
            Ticket.status == "pending_review",
            Ticket.version == expected_version,
        )
        .values(status=new_status, events=new_events, version=expected_version + 1)
        # synchronize_session=False：跳过 ORM 内存同步，后续通过 session.refresh(ticket) 从库里重新读取最新状态。
        .execution_options(synchronize_session=False)
    ).rowcount

    if not updated:
        session.rollback()
        raise HTTPException(status_code=409, detail="工单已被其他人审批，请刷新后重试")
    session.commit()
    # 刷新 ORM 实例以同步最新 status、events 与自增后的 version，确保返回给前端的数据与数据库一致。
    session.refresh(ticket)
    return ticket
