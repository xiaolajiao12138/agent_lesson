"""早期智能体问答历史实验模型（演示 `JSON` 列配合 `MutableList` 的原地变更追踪写法）。

【作用是什么】
定义 `agents` 表对应的 ORM 模型 `Agent`，用于将简单消息与其关联的历史列表持久化到数据库。
（注：正式多轮会话架构已拆分为 `conversation.py` 中的 `Conversation` + `ConversationMessage` 两张表。）

【类似的方法 / 替代方案】
1. 普通 `mapped_column(JSON)`：每次修改列表必须重新赋值整个新列表（`obj.history = obj.history + [x]`），
   原地调用 `obj.history.append(x)` 不会被 SQLAlchemy 感知为脏数据；
2. 规范化拆分为父子两张表（如 `conversation.py`），每条历史消息单独存一行，支持按条检索、分页与状态标记；
3. SQLAlchemy 1.x 旧写法 `Column(JSON)` 或 Django ORM 的 `JSONField`。

【为什么要用这个方法】
使用 `MutableList.as_mutable(JSON)` 包装后，SQLAlchemy 会拦截列表的 `.append()`、`.pop()`、`[i] = ...`
等原地修改操作并自动标记字段已变脏，从而在提交事务时正确生成 `UPDATE` SQL；同时 `default=list`
传入可调用工厂而非可变对象 `[]`，避免多行记录共享同一个列表实例。
"""

from sqlalchemy import JSON
from sqlalchemy.ext.mutable import MutableList
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class Agent(Base):
    """智能体简单消息历史 ORM 模型（映射表 `agents`）。

    【作用是什么】
    使用 SQLAlchemy 2.0 的 `Mapped[T]` + `mapped_column()` 风格声明字段：
    - `message`：作为主键的文本消息标识；
    - `history`：可追踪原地修改的 JSON 列表列，默认初始化为空列表。

    【为什么采用 SQLAlchemy 2.0 `Mapped` 语法】
    相比 1.x 的 `Column(String, primary_key=True)`，2.0 写法直接把 Python 类型注解与数据库列声明合二为一，
    静态类型检查器可以准确推断 `agent.history` 的类型为 `list[str | None]`。
    """

    __tablename__ = "agents"
    message: Mapped[str] = mapped_column(primary_key=True)
    # MutableList.as_mutable(JSON)：监听列表原地变更（append/extend 等）；
    # default=list：每次创建记录时调用 list() 生成独立新列表，切忌写成 default=[]。
    history: Mapped[list[str | None]] = mapped_column(
        MutableList.as_mutable(JSON),
        default=list,
    )
