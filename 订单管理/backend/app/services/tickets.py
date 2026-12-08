"""工单归属校验与幂等创建；身份信息只从登录用户获取。"""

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
    if user.role not in {"customer", "admin"}:
        raise HTTPException(status_code=403, detail="当前身份无权访问工单")


def replay_ticket(ticket: Ticket, payload: agentticketsInput) -> Ticket:
    if ticket.question != payload.question or ticket.order_id != payload.order_id:
        raise HTTPException(status_code=409, detail="此提交编号已用于其他内容，请重新提交")
    return ticket


def create_ticket(
    session: Session, user: User, payload: agentticketsInput, idempotency_key: str
) -> Ticket:
    check_role(user)
    replay_query = select(Ticket).where(
        Ticket.tenant_id == user.tenant_id,
        Ticket.customer_id == user.id,
        Ticket.idempotency_key == idempotency_key,
    )
    previous = session.scalars(replay_query).one_or_none()
    if previous is not None:
        return replay_ticket(previous, payload)

    if payload.order_id is not None:
        order_query = (
            select(Order)
            .join(User, User.username == Order.username)
            .where(Order.id == payload.order_id, User.tenant_id == user.tenant_id)
        )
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
        version=1,
        created_at=created_at,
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
    """审批工单；拒绝时必须提供理由。"""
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
    new_events = [*(ticket.events or []), new_event]
    updated = session.execute(
        update(Ticket)
        .where(
            Ticket.id == ticket_id,
            Ticket.tenant_id == user.tenant_id,
            Ticket.status == "pending_review",
            Ticket.version == expected_version,
        )
        .values(status=new_status, events=new_events, version=expected_version + 1)
        .execution_options(synchronize_session=False)
    ).rowcount

    if not updated:
        session.rollback()
        raise HTTPException(status_code=409, detail="工单已被其他人审批，请刷新后重试")
    session.commit()
    session.refresh(ticket)
    return ticket
