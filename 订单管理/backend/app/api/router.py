"""业务路由总入口：集中汇总并注册登录认证、订单管理、智能客服、人工工单与知识库子路由。

【模块作用】
- 作为整个后端 API 层的唯一聚合点，将分散在 `routes/` 目录下各业务模块定义的 `APIRouter`
  统一挂载到顶层 `router` 上，再由 `app/main.py` 一次性挂载到 FastAPI 应用实例。

【类似的方法 / 替代方案】
1. 直接全部写在 `main.py` 的 `@app.get/@app.post` 上：
   适合只有 3~5 个接口的极简脚本；接口变多后 `main.py` 会迅速膨胀、难以多人协作。
2. 动态扫描目录自动注册（利用 `pkgutil` / `importlib` 反射发现子路由）：
   无需手动导入新文件，但依赖命名约定，IDE 跳转和静态类型检查变弱，排错不够直观。
3. 按 API 版本再包一层前缀路由器（如 `APIRouter(prefix="/api/v1")`）：
   适合对外开放多版本兼容接口的大型平台；本学习项目路由结构清晰、规模可控，暂无需多版本并存。

【为什么要用这个方法】
- 使用 FastAPI 原生 `APIRouter` 分模块拆分 + 本文件显式导入聚合，兼顾了“职责清晰、按业务解耦”
  与“入口一目了然、IDE 静态可追踪”两大优点，新增业务模块只需多加一个导入和元组项即可。
"""

from fastapi import APIRouter

from .routes.agent import agent_router, ticket_router
from .routes.auth import auth_router
from .routes.memory import memory_router
from .routes.order import order_router
from .routes.uploadfile import upload_file_router

# 顶层业务路由聚合器，最终由 main.py 通过 app.include_router(router) 挂载到 FastAPI 应用。
router = APIRouter()
# routerlist:list = [agent_router,ticket_router,auth_router,order_router]

# 逐个注册业务子路由：
# - 作用：把每个子路由自带的 prefix（如 /agent、/tickets、/auth、/order、/knowledge）与 OpenAPI tags 合并进总路由表。
# - 类似做法：也可以逐行写多个 router.include_router(...)（如下方被注释掉的写法），
#   或者按模块追加统一前缀/全局依赖（例如 include_router(..., dependencies=[...])）。
# - 为什么用元组循环：元组不可变、写法紧凑，一眼就能看全当前已启用的全部业务路由清单。
for sub_route in (
    agent_router,
    ticket_router,
    auth_router,
    order_router,
    upload_file_router,
    memory_router,
):
    router.include_router(sub_route)
# router.include_router(agent_router)
# router.include_router(ticket_router)
# router.include_router(auth_router)
# router.include_router(order_router)
