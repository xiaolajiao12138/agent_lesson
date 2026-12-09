"""业务路由入口：注册已有登录、订单和智能客服接口。"""

from fastapi import APIRouter

from .routes.agent import agent_router, ticket_router
from .routes.auth import auth_router
from .routes.order import order_router
from .routes.uploadfile import upload_file_router

router = APIRouter()
# routerlist:list = [agent_router,ticket_router,auth_router,order_router]
for sub_route in (agent_router, ticket_router, auth_router, order_router, upload_file_router):
    router.include_router(sub_route)
# router.include_router(agent_router)
# router.include_router(ticket_router)
# router.include_router(auth_router)
# router.include_router(order_router)
