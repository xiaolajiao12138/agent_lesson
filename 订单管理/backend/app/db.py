"""数据库基础连接层：Engine 管理连接池，sessionmaker 创建会话，Session 管理单次数据库工作单元。

【作用是什么】
集中封装 SQLAlchemy 2.0 的声明式模型基类 `Base`、数据库引擎构建函数 `build_engine()`、
FastAPI 依赖注入会话生成器 `get_session()` 以及路由参数类型别名 `Database`。
本模块只提供基础设施（会话与 ORM 基类），不定义具体业务表，也不在此处隐式建表或执行业务 SQL。
知识对应：SQLAlchemy、上下文管理器、yield、FastAPI Depends。

【类似的方法 / 替代方案】
1. 模块级全局 `engine = create_engine(...)` + 全局 `SessionLocal = sessionmaker(...)`：导入模块即连库。
2. 异步 ORM 栈：`create_async_engine` + `async_sessionmaker` + `aiosqlite` / `asyncpg`。
3. 其他框架/工具：SQLModel（结合 Pydantic 与 SQLAlchemy）、Tortoise ORM、Django ORM 或原生 `sqlite3`。

【为什么要用这个方法】
1. 与应用工厂 `create_app()` 配合按需构建 `Engine` 并挂载到 `app.state`，而不是模块级全局单例，
   这样单元测试可以为每个用例注入独立的 SQLite 内存库或临时文件库，互不污染。
2. 在本项目以 SQLite 为默认数据库的教学与中小规模并发场景下，同步 `Engine` + FastAPI 线程池调度
   心智负担更低、调试更直观，同时保持与未来切换 PostgreSQL / MySQL 的良好兼容性。
"""

from collections.abc import Iterator
from pathlib import Path
from typing import Annotated, TypeAlias

from fastapi import Depends, Request
from sqlalchemy import create_engine, event
from sqlalchemy.engine import make_url
from sqlalchemy.orm import DeclarativeBase, Session

from .core.config import BACKEND_DIR, Settings


class Base(DeclarativeBase):
    """所有 SQLAlchemy ORM 数据模型的统一声明式基类（如 Order、Ticket、User、Conversation 等）。

    【作用是什么】
    内部维护 `Base.metadata` 注册表。每当业务模型类继承 `Base`，其表结构元数据就会自动注册进来，
    供启动阶段 `Base.metadata.create_all(bind=engine)` 或 Alembic 迁移工具统一建表。

    【类似的方法 / 替代方案】
    - SQLAlchemy 1.x 的 `Base = declarative_base()` 工厂函数；
    - SQLAlchemy 2.0 的装饰器注册 `registry().mapped` 或传统表映射 `mapper_registry.map_imperatively()`；
    - SQLModel 的 `class Model(SQLModel, table=True)`。

    【为什么要用这个方法】
    `DeclarativeBase` 是 SQLAlchemy 2.0 官方推荐的现代写法，原生支持 `Mapped[T]` 与 `mapped_column()`
    静态类型推导，能让 IDE、mypy、Pyright 准确检查模型字段类型，减少运行期拼写或类型错误。
    """


def build_engine(settings: Settings):
    """根据配置构建并初始化 SQLAlchemy 数据库引擎（Engine）。

    【作用是什么】
    1. 解析 `settings.database_url`，为连接池开启探活（`pool_pre_ping=True`）。
    2. 针对 SQLite 做三项关键适配：
       - 将相对路径统一锚定到 `BACKEND_DIR` 并自动创建父目录，消除不同工作目录启动导致的建库跑偏；
       - 设置 `check_same_thread=False` 与 `timeout=10`，兼容 FastAPI 多线程请求及短暂写锁等待；
       - 通过 `connect` 事件监听器在每条新连接上执行 `PRAGMA foreign_keys=ON`，开启外键约束。

    【类似的方法 / 替代方案】
    - 直接写死 `create_engine("sqlite:///./data/orders.db")`；
    - 在每条业务 SQL 前手动检查外键完整性，或改用 PostgreSQL（天然开启外键且无需 `check_same_thread`）；
    - 使用 `StaticPool` 配合内存数据库 `sqlite:///:memory:` 做纯内存测试。

    【为什么要用这个方法】
    - `pool_pre_ping=True` 能在借出连接前做轻量连通性探测，防止数据库重启或连接超时后首次请求直接报错；
    - SQLite 默认关闭外键约束且默认禁止跨线程复用连接，若不在此统一配置，外键级联删除（`ondelete="CASCADE"`）
      不会生效，且 FastAPI 线程池处理同步路由时会触发 `ProgrammingError` 线程异常；
    - 相对路径基于 `BACKEND_DIR` 解析，保证无论从项目根目录还是 `backend/` 目录启动都访问同一份数据库文件。
    """
    # 使用 make_url 解析连接串为结构化 URL 对象，避免手写字符串 split/replace 破坏特殊字符或参数
    url = make_url(settings.database_url)
    # pool_pre_ping=True：每次从连接池取出连接前先探活，避免拿到已断开的“僵尸连接”
    options = {"pool_pre_ping": True}
    if url.get_backend_name() == "sqlite":
        # 仅对落盘文件型 SQLite 做路径归一化，保留 ":memory:" 内存库原样供测试使用
        if url.database and url.database != ":memory:":
            database_path = Path(url.database)
            if not database_path.is_absolute():
                database_path = BACKEND_DIR / database_path
            # 自动建好父目录（如 backend/data），避免首次启动因目录不存在报 OperationalError
            database_path.parent.mkdir(parents=True, exist_ok=True)
            url = url.set(database=str(database_path))
        # check_same_thread=False：允许 FastAPI 线程池中的不同工作线程使用会话；
        # timeout=10：SQLite 并发写入遇到库级锁时最多等待 10 秒再抛出 database is locked
        options["connect_args"] = {"check_same_thread": False, "timeout": 10}
    engine = create_engine(url, **options)
    if url.get_backend_name() == "sqlite":

        @event.listens_for(engine, "connect")
        def enable_foreign_keys(connection, _record):
            """SQLite 连接建立事件钩子：强制启用外键约束。

            【作用是什么】
            在底层 DBAPI 连接每次创建时执行 `PRAGMA foreign_keys=ON`，使所有 `ForeignKey`
            （如工单关联订单/用户、知识切片 `ondelete="CASCADE"` 级联删除）真正由数据库层强制校验。

            【类似的方法 / 替代方案】
            - 仅在应用层代码里手动检查关联 ID 是否存在、手动先删子表再删主表；
            - 使用原生默认开启外键的数据库（如 PostgreSQL、MySQL InnoDB）。

            【为什么要用这个方法】
            SQLite 的 `PRAGMA foreign_keys` 是连接级别开关且默认为 OFF；挂在 Engine 的 `connect`
            事件上能确保连接池里的每一条连接自动生效，比业务代码里零散维护引用完整性更可靠。
            """
            cursor = connection.cursor()
            try:
                cursor.execute("PRAGMA foreign_keys=ON")
            finally:
                cursor.close()

    return engine


def get_session(request: Request) -> Iterator[Session]:
    """FastAPI 请求级数据库会话依赖（生成器型依赖）。

    【作用是什么】
    为每个 HTTP 请求从 `request.app.state.sessions` 工厂创建一个独立的 `Session`，通过 `yield`
    注入给路由函数；请求处理完毕（无论正常返回还是抛出异常）后，`with` 上下文管理器自动关闭会话并
    归还底层连接到连接池。注意：`with` 只负责 `close()`，不代表自动 `commit()`；
    未来写接口时，由业务入口显式使用 `with session.begin()` 管理提交和回滚。

    【类似的方法 / 替代方案】
    - 在中间件里统一开启 Session 并自动 commit/rollback（类似 Open-Session-in-View）；
    - 在每个路由函数内部手工 `session = SessionLocal(); try: ... finally: session.close()`；
    - 直接导入模块级全局 `SessionLocal()` 而非通过 `request.app.state.sessions` 获取。

    【为什么要用这个方法】
    1. 相比手工 `try/finally`，FastAPI 的 `yield` 依赖会自动在响应发送前执行清理，杜绝忘记关连接导致的连接池耗尽；
    2. 相比中间件自动提交，由业务层显式 `with session.begin()` 控制事务边界更清晰，避免只读接口产生多余事务或部分写入难以控制；
    3. 通过 `request.app.state.sessions` 获取工厂，天然绑定当前 `FastAPI` 实例，完美支持多实例并发测试。
    """
    with request.app.state.sessions() as session:
        yield session


# Database 类型别名：将 `Session` 类型与 `Depends(get_session)` 依赖声明打包在一起。
# 【作用是什么】路由函数只需写 `db: Database`，FastAPI 就会自动注入当前请求的数据库会话。
# 【类似的方法】传统写法是在每个路由参数重复写 `db: Session = Depends(get_session)`。
# 【为什么要用这个方法】符合 FastAPI 0.95+ 官方推荐的 `Annotated` 风格，大幅减少路由签名样板代码，
# 同时保持 IDE 类型提示完全准确且方便在多个路由间复用同一依赖定义。
Database: TypeAlias = Annotated[Session, Depends(get_session)]
