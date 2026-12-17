import sys
from logging.config import fileConfig
from pathlib import Path

from alembic import context

# 确保在 backend 目录下运行 alembic 时能正确导入 app 包
BACKEND_DIR = Path(__file__).resolve().parents[1]
if str(BACKEND_DIR) not in sys.path:
    sys.path.insert(0, str(BACKEND_DIR))

from app.core.config import Settings  # noqa: E402
from app.db import Base, build_engine  # noqa: E402

# 关键：必须显式导入全部 ORM 模型，把所有表注册进 Base.metadata，否则 autogenerate 会漏表或误删表！
from app.models import conversation, knowledge, order, ticket, user  # noqa: E402

# 显式引用这些模型模块，防止编辑器/Ruff保存时误判为“未使用导入”自动删除
_REGISTERED_MODELS = (conversation, knowledge, order, ticket, user)
config = context.config
if config.config_file_name is not None:
    fileConfig(config.config_file_name)

# 把项目所有 ORM 表的元数据交给 Alembic 对比
target_metadata = Base.metadata


def run_migrations_offline() -> None:
    """离线模式：只生成 SQL 脚本不连数据库。"""
    settings = Settings.from_env()
    is_sqlite = settings.database_url.startswith("sqlite")
    context.configure(
        url=settings.database_url,
        target_metadata=target_metadata,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        render_as_batch=is_sqlite,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    """在线模式：复用项目 build_engine 连接真实数据库并执行迁移。"""
    settings = Settings.from_env()
    connectable = build_engine(settings)
    is_sqlite = connectable.url.get_backend_name() == "sqlite"

    with connectable.connect() as connection:
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite,
        )
        with context.begin_transaction():
            context.run_migrations()
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
