from fastapi import APIRouter
from sqlalchemy import select

from ...db import Database
from ...models.order import Order
from ...schemas.base import ApiResponse
from ...schemas.order import OrderInput, OrderResult

order_router = APIRouter(prefix="/order", tags=["订单列表"])


@order_router.post("/list", response_model=ApiResponse[OrderResult])
def oderlist(payload: OrderInput, session: Database) -> ApiResponse[OrderResult]:
    order = session.scalars(select(payload.order).where(Order.order == payload.order)).one_or_none()
    return ApiResponse(data=order)
