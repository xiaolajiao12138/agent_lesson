"""订单管理应用工厂：装配后端基础框架（生命周期、数据库、CORS、异常、日志追踪与统一路由）。

阅读顺序：core/config.py → create_app() → lifespan() → db.get_session()。
启动：python -m uvicorn app.main:create_app --factory --host 127.0.0.1 --port 8001 --reload

【作用是什么】
作为整个 FastAPI 后端的装配入口，负责把配置、数据库引擎与会话工厂、大模型客户端、
跨域策略、全局异常拦截器、请求链路追踪中间件以及 `/api` 业务路由组装成一个完整的 ASGI 应用。

【类似的方法 / 替代方案】
1. 模块顶层全局单例：`app = FastAPI()` 直接写在文件顶层，配合 `uvicorn app.main:app` 启动。
2. 面向对象封装类：定义 `class Application` 维护所有组件后再暴露 `.asgi_app`。

【为什么要用这个方法】
采用“应用工厂模式（Application Factory）”+ `uvicorn --factory`：
- 避免模块被 `import` 时就立刻读取环境变量、连接数据库或初始化全局状态；
- 自动化测试可以直接调用 `create_app(test_settings)` 为不同测试隔离独立数据库与配置，可测试性远高于全局单例。
"""

import logging
from contextlib import asynccontextmanager
from time import perf_counter
from uuid import uuid4

from fastapi import FastAPI, Request
from fastapi.middleware.cors import CORSMiddleware
from fastapi.responses import JSONResponse
from langgraph.checkpoint.sqlite.aio import AsyncSqliteSaver
from sqlalchemy import select
from sqlalchemy.orm import Session, sessionmaker

from .api.router import router
from .core.config import Settings
from .core.errors import register_exception_handlers
from .core.llm import create_async_openai_client
from .core.rate_limit import SlidingwindowLimiter
from .core.security import hash_password
from .db import Base, build_engine
from .models import memory as _memory_models  # noqa: F401
from .models.user import User
from .services.conversations import reconcile_all_unfinished_on_startup
from .services.memory import SQLAlchemyMemoryStore

# 挂载到 "uvicorn.error" 命名空间的子日志器：
# 【作用是什么】复用 Uvicorn 已配置好的终端日志 Handler 与日志级别，输出带 request_id 的请求日志与异常栈。
# 【类似的方法】使用 `logging.getLogger(__name__)` 并单独配置 `logging.basicConfig()`，或引入 `loguru` / `structlog`。
# 【为什么要用这个方法】无需额外配置 Handler 即可在 Uvicorn 控制台直接看到 INFO/ERROR 日志，且零第三方依赖。
logger = logging.getLogger("uvicorn.error.order_management")


def create_app(settings: Settings | None = None) -> FastAPI:
    """FastAPI 应用工厂函数：每次调用都会创建一个彼此隔离的全新应用实例。

    【作用是什么】
    1. 加载配置 `Settings` 并构建数据库 `Engine`。
    2. 定义并绑定 `lifespan` 生命周期钩子（启动时建表、播种演示账号、初始化 LLM 客户端；关闭时回收资源）。
    3. 实例化 `FastAPI`，将 `settings` 和 `sessionmaker` 存入 `app.state`。
    4. 注册 `CORSMiddleware`、全局异常处理器、`trace_request` 追踪中间件以及 `/api` 业务总路由。

    【类似的方法 / 替代方案】
    - 直接在模块顶层创建全局 `app = FastAPI()`，测试时通过 `monkeypatch` 篡改全局变量或环境变量。

    【为什么要用这个方法】
    通过可选参数 `settings: Settings | None = None` 实现依赖注入：
    - 生产/开发启动时传 `None`，自动走 `Settings.from_env()` 读取 `.env` 与系统环境变量；
    - 单元测试时传入自定义 `Settings`（如临时 SQLite 路径、关闭真实 LLM），彻底避免跨用例状态污染。
    """
    settings = settings or Settings.from_env()
    engine = build_engine(settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        """ASGI 应用生命周期上下文管理器（负责启动初始化与停机资源清理）。

        【作用是什么】
        - `yield` 之前（启动阶段）：自动创建所有 ORM 数据表、初始化幂等的演示账号（`customer` 与 `admin`），
          并在大模型配置齐全时创建 `AsyncOpenAI` 异步客户端挂载到 `app.state.llm_client`。
        - `yield` 之后（关闭阶段）：在嵌套 `try...finally` 中先后关闭模型客户端底层 HTTP 连接池并释放数据库引擎连接池。

        【类似的方法 / 替代方案】
        - FastAPI 旧版装饰器 `@app.on_event("startup")` 和 `@app.on_event("shutdown")`（官方已标记为弃用）；
        - 生产环境数据库建表与变更通常会用 Alembic 迁移脚本替代 `Base.metadata.create_all`。

        【为什么要用这个方法】
        1. `lifespan` 是 FastAPI / Starlette 当前官方标准，将“资源申请”与“资源释放”写在同一个上下文管理器中，
           不需要靠全局变量在 startup 和 shutdown 两个函数间传递 `client`、`engine` 等句柄；
        2. 双层 `finally` 确保即便关闭大模型客户端出现异常，也一定会执行 `engine.dispose()`，防止连接泄漏。
        """
        # 自动在SQLite中创建所有继承了Base的数据表
        # 注：仅创建尚不存在的表（幂等），不会自动修改已有表结构；生产级迭代通常配合 Alembic 迁移管理
        Base.metadata.create_all(bind=engine)
        with Session(engine) as session:
            with session.begin():
                exists = session.scalars(
                    select(User).where(User.username == "customer")
                ).one_or_none()
                if exists is None:
                    # 首次启动时播种默认演示客户与管理员账号，方便开箱即用联调前端
                    session.add_all(
                        [
                            User(
                                id="u-customer-01",
                                username="customer",
                                password=hash_password("123456"),
                                name="测试客户小李",
                                role="customer",
                                tenant_id="shop_01",
                            ),
                            User(
                                id="u-admin-01",
                                username="admin",
                                password=hash_password("123456"),
                                name="管理员李总",
                                role="admin",
                                tenant_id="shop_01",
                            ),
                        ]
                    )
                elif exists.role == "custormer":
                    # 修复早期演示账号的拼写，避免登录响应的角色校验失败。
                    exists.role = "customer"

                # 已有演示库也要独立检查 super，避免因 customer 已存在而跳过。
                if session.scalar(select(User.id).where(User.username == "super")) is None:
                    session.add(
                        User(
                            id="u-super-01",
                            username="super",
                            password=hash_password("123456"),
                            name="超级管理员李总",
                            role="admin",
                            tenant_id="shop_01",
                        )
                    )
        # 客户端初始化不会产生模型请求。配置不齐全时保持 None，业务接口自行处理。
        # client = create_async_openai_client(settings) if settings.model_configured else None
        # app.state.llm_client = client
        # try:
        #     # 将控制权交回 FastAPI/Uvicorn 开始接收并处理 HTTP 请求
        #     yield
        # finally:
        #     try:
        #         if client is not None:
        #             await client.close()
        #     finally:
        #         # 即使模型客户端关闭失败，也必须释放数据库连接池。
        #         engine.dispose()
        client = create_async_openai_client(settings) if settings.model_configured else None
        app.state.llm_client = client
        try:
            async with AsyncSqliteSaver.from_conn_string(
                settings.resolved_checkpoint_path
            ) as checkpointer:
                await checkpointer.setup()
                app.state.checkpointer = checkpointer
                await reconcile_all_unfinished_on_startup(app.state.sessions, checkpointer)
                try:
                    yield
                finally:
                    if client is not None:
                        await client.close()
        finally:
            engine.dispose()

    app = FastAPI(
        title=settings.app_name,
        version="0.1.0",
        lifespan=lifespan,
        description="仅提供后端框架。业务路由有意留空，请按 docs/接口练习约定.md 自行实现。",
    )
    # 将实例级配置与会话工厂挂在 app.state 上，而不是模块全局变量，实现多应用实例彻底隔离
    app.state.settings = settings
    app.state.stream_limiter = SlidingwindowLimiter(limit=20, window_seconds=60)
    app.state.login_limiter = SlidingwindowLimiter(limit=10, window_seconds=60)
    app.state.refresh_limiter = SlidingwindowLimiter(limit=30, window_seconds=60)
    # sessionmaker(bind=engine, expire_on_commit=False)：
    # 【作用是什么】配置用于创建每个请求独立 Session 的工厂。
    # 【类似的方法】默认 `expire_on_commit=True`（提交后立刻使 ORM 对象所有属性过期）。
    # 【为什么要用这个方法】本项目在 `with session.begin()` 提交事务后，常需继续把 ORM 对象序列化为
    # Pydantic 响应或读取其字段；设 `expire_on_commit=False` 可防止提交后访问属性触发隐式二次查询或
    # 在 Session 关闭后抛出 `DetachedInstanceError`。
    app.state.sessions = sessionmaker(bind=engine, expire_on_commit=False)
    # 挂载对接 agent_user_memories 业务表的 LangGraph BaseStore 持久化长期记忆存储
    app.state.memory_store = SQLAlchemyMemoryStore(app.state.sessions)
    # 配置跨域资源共享（CORS）中间件：
    # 【作用是什么】允许来自白名单源（默认 Vite 前端 5174 端口）的浏览器跨域调用后端 API 并处理预检 OPTIONS 请求。
    # 【类似的方法】在开发期完全依赖 Vite `server.proxy` 反向代理，或在 Nginx 层统一加 `Access-Control-Allow-*` 响应头。
    # 【为什么要用这个方法】前后端分离开发时，后端显式配置 `allow_origins` 白名单，同时设 `allow_credentials=False`
    # （本项目采用 Bearer Token 放在请求头，而非 Cookie 鉴权），兼顾开发联调便利性与基本跨站安全性。
    app.add_middleware(
        CORSMiddleware,
        allow_origins=list(settings.cors_origins),
        allow_credentials=False,
        allow_methods=["*"],
        allow_headers=["*"],
    )
    register_exception_handlers(app)

    @app.middleware("http")
    async def trace_request(request: Request, call_next):
        """HTTP 请求全链路追踪与兜底异常拦截中间件。

        【作用是什么】
        1. 为每个请求生成全局唯一的 32 位十六进制 `request_id` 并存入 `request.state.request_id`；
        2. 使用高精度单调时钟 `perf_counter()` 统计请求耗时；
        3. 兜底捕获下游未被处理的未知异常，记录完整堆栈并返回符合前端约定的统一 500 JSON；
        4. 将 `X-Request-ID` 写入响应头并输出结构化访问日志，方便前后端按编号精准排查。

        【类似的方法 / 替代方案】
        - 继承 Starlette `BaseHTTPMiddleware` 类或编写纯 ASGI 中间件（`async def __call__(scope, receive, send)`）；
        - 引入 OpenTelemetry / `asgi-correlation-id` 等专业观测组件。

        【为什么要用这个方法】
        1. 相比纯 ASGI 中间件，`@app.middleware("http")` 代码直观、易读易学，非常适合教学和中小项目；
        2. `perf_counter()` 是单调递增时钟，不受系统时间回拨/NTP 校时影响，比 `time.time()` 更适合计算耗时；
        3. 在此处兜底未捕获异常，可确保哪怕发生意料之外的 Bug，前端也能收到标准的 `{code, message, data, request_id}`
           结构而不会因为非 JSON 的纯文本 500 响应崩溃，且不会向前端泄露内部敏感堆栈。
        """
        request_id = uuid4().hex
        request.state.request_id = request_id
        started = perf_counter()
        try:
            response = await call_next(request)
        except Exception:
            logger.exception("未处理异常 request_id=%s", request_id)
            response = JSONResponse(
                status_code=500,
                content={
                    "code": 500,
                    "message": "服务内部错误，请根据请求编号排查",
                    "data": None,
                    "request_id": request_id,
                },
            )
        response.headers["X-Request-ID"] = request_id
        logger.info(
            "request_id=%s method=%s status=%s duration_ms=%.1f",
            request_id,
            request.method,
            response.status_code,
            (perf_counter() - started) * 1000,
        )
        return response

    # 业务路由统一在 api/router.py 注册，并通过 prefix="/api" 统一挂载在 /api 前缀下。
    app.include_router(router, prefix="/api")
    return app
