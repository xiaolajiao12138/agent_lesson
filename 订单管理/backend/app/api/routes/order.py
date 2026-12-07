from datetime import datetime
from uuid import uuid4

from fastapi import APIRouter, Depends, HTTPException
from sqlalchemy import func, select

from ...db import Database
from ...models.order import Order
from ...models.user import User
from ...schemas.base import ApiResponse
from ...schemas.order import OrderInput, OrderResult, OrderUpdateInput
from .auth import get_current_user

order_router = APIRouter(prefix="/order", tags=["订单列表"])


@order_router.post("/list", response_model=ApiResponse[OrderResult])
def orderlist(
    payload: OrderInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[OrderResult]:
    """通过 Token 确定当前账号，再按可选的订单号和状态筛选、分页。"""
    if payload.page < 1:
        raise HTTPException(status_code=422, detail="页码必须大于等于1")
    if not 1 <= payload.page_size <= 100:
        raise HTTPException(status_code=422, detail="每页数量必须在1-100之间")
    offset = (payload.page - 1) * payload.page_size
    order_no = payload.order.strip()
    status_no = payload.status.strip()
    query = select(Order).filter_by(username=current_user.username)
    if order_no:
        query = query.filter_by(order=order_no)
    if status_no:
        query = query.filter_by(status=status_no)
    # 把之前的按账号，订单号，状态筛选的查询作为子查询，func.count()统计这份查询有多少条数据session.scalar()执行SQL，取出统计数字
    total = session.scalar(select(func.count()).select_from(query.subquery())) or 0
    orders = session.scalars(
        query.order_by(Order.id.asc()).offset(offset).limit(payload.page_size)
    ).all()
    records = [
        {
            "id": order.id,
            "order": order.order,
            "username": order.username,
            "role": order.role,
            "money": order.money,
            "status": order.status,
        }
        for order in orders
    ]
    return ApiResponse[OrderResult](
        data=OrderResult(
            item=records,
            total=total,
            page=payload.page,
            page_size=payload.page_size,
        )
    )


@order_router.post("/create", response_model=ApiResponse[None])
def create_order(
    payload: OrderInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    sub_order = payload.order.strip()
    sub_money = payload.money.strip()
    if not sub_order:
        raise HTTPException(status_code=422, detail="订单号不能为空")
    if not sub_money:
        raise HTTPException(status_code=422, detail="订单金额不能为空")
    # 检查订单号是否已存在
    validate_order = session.scalar(select(Order).filter_by(order=sub_order))
    if validate_order:
        raise HTTPException(status_code=200, detail="订单号已存在")
    # 订单不存在，就新创建订单
    new_order = Order(
        id=uuid4().hex,
        order=sub_order,
        role=current_user.role,
        money=sub_money,
        status="pending_payment",
        username=current_user.username,
        created_at=datetime.now().strftime("%Y-%m-%d %H:%M:%S"),
    )
    session.add(new_order)
    session.commit()
    return ApiResponse(
        data=None,
        message=f"订单 {sub_order} 创建成功",
    )


@order_router.post("/detail", response_model=ApiResponse[None])
def order_detail(payload: OrderInput) -> ApiResponse[None]:
    """订单详情接口，暂未实现"""
    return ApiResponse(
        data=None,
        message="订单详情接口暂未实现",
    )


@order_router.post("/update", response_model=ApiResponse[None])
def update_order(
    payload: OrderUpdateInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[None]:
    """更新订单状态"""
    update_id = payload.id.strip()
    update_money = payload.money.strip()
    if not update_money:
        raise HTTPException(status_code=422, detail="订单金额不能为空")
    # 检查订单号是否存在
    existing_order = session.scalar(
        select(Order).filter_by(id=update_id, username=current_user.username)
    )
    if not existing_order:
        raise HTTPException(status_code=200, detail="订单号不存在")
    existing_order.money = update_money
    existing_order.status = payload.status
    session.commit()
    return ApiResponse(
        data=None,
        message=f"订单 {update_id} 更新成功",
    )
