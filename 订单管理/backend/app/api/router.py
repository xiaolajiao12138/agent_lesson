"""业务路由入口：当前特意留空，供你自己练习实现接口。

将来在 routes/ 下分别编写 auth.py、orders.py、assistant.py、tickets.py，
再在这里使用 router.include_router(你的路由) 注册。不要直接在 main.py 堆业务逻辑。
"""

from fastapi import APIRouter

from .routes.auth import auth_router
from .routes.order import order_router

router = APIRouter()
router.include_router(auth_router)
router.include_router(order_router)
