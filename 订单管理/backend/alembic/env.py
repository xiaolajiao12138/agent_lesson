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
from app.models import conversation, knowledge, memory, order, ticket, user  # noqa: E402

# 显式引用这些模型模块，防止编辑器/Ruff保存时误判为“未使用导入”自动删除
_REGISTERED_MODELS = (conversation, knowledge, memory, order, ticket, user)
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
        if is_sqlite:
            # 关键：SQLite 的 batch_alter_table 重建表时会执行 DROP TABLE 旧表；
            # 必须先临时关闭外键（在事务外生效），否则会触发 ON DELETE CASCADE 清空子表数据！
            # 注意：直接通过底层 DBAPI 连接执行 PRAGMA，避免触发 SQLAlchemy 2.0 的 autobegin；
            # 否则 Alembic 会认为外层已存在事务，导致 context.begin_transaction() 退出时不提交而静默回滚！
            connection.connection.dbapi_connection.execute("PRAGMA foreign_keys=OFF")
        context.configure(
            connection=connection,
            target_metadata=target_metadata,
            render_as_batch=is_sqlite,
        )
        with context.begin_transaction():
            context.run_migrations()
        if is_sqlite:
            # 迁移完成后重新开启外键并校验引用完整性，若有破坏外键的数据立刻报错提醒
            raw_conn = connection.connection.dbapi_connection
            raw_conn.execute("PRAGMA foreign_keys=ON")
            violations = raw_conn.execute("PRAGMA foreign_key_check").fetchall()
            if violations:
                raise RuntimeError(f"迁移后外键完整性校验失败: {violations}")
    connectable.dispose()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
