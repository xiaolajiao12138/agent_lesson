from db import Database
from fastapi import APIRouter
from sqlalchemy import select

from ...models.order import Order
from ...schemas.base import ApiResponse
from ...schemas.order import OrderInput, OrderResult

order_router = APIRouter(prefix="/auth", tags=["登录与身份"])


@order_router.post("/oder/list", response_model=ApiResponse[OrderResult])
def oderlist(payload: OrderInput, session: Database) -> ApiResponse[OrderResult]:
    print("111")
    order = session.scalars(select(payload.order).where(Order.order == payload.order)).one_or_none()
    return ApiResponse(data=order)
