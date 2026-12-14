"""数据模型（ORM）子包：存放所有继承自 `app.db.Base` 的 SQLAlchemy 业务表模型。

【作用是什么】
按业务领域分文件定义数据库表结构（用户 `user.py`、订单 `order.py`、工单 `ticket.py`、
智能体会话 `conversation.py`、知识库文档与切片 `knowledge.py` 等），让表结构定义与路由/业务逻辑解耦。

【类似的方法 / 替代方案】
1. 单文件 `models.py`：把所有 ORM 类写在一个文件里（适合表很少的微型脚本，表一多就难以维护）；
2. 在 `__init__.py` 中集中导入全部模型并统一暴露，供 Alembic `target_metadata` 扫描。

【为什么要用这个方法】
按业务域拆分为独立模块，查阅“订单表”或“知识库表”时定位清晰，也避免多人协作编辑同一大文件产生冲突。
注意：SQLAlchemy 只有在模型模块被 `import` 之后才会将其注册到 `Base.metadata`，因此本项目中各路由模块
或入口模块导入模型后，`Base.metadata.create_all(bind=engine)` 才能自动建出对应的表。
"""
