"""业务服务层包初始化文件：编排模型问答、会话管理、知识库检索、订单及转人工工单流程。

【模块作用】
- 标识 `app/services` 为 Python 包，承担本项目经典三层架构（路由层 `api/` -> 服务层 `services/` -> 数据模型层 `models/`）
  中的核心业务逻辑与事务编排职责。
- 当前包含的主要业务服务子模块：
  - `conversations.py`：服务端多轮会话持久化、历史格式还原与单会话并发锁管理；
  - `knowledge.py`：文档文本提取、滑动窗口切片、Embedding 向量化与混合检索（RAG）；
  - `tickets.py`：转人工工单的幂等创建、多租户/角色可见性隔离与乐观锁审批；
  - `agent.py` / `agent_stream.py`：大模型提示词、工具编排与流式 SSE 输出。

【类似的方法 / 替代方案】
- 有些项目会在 `__init__.py` 中集中 `from .xxx import ...` 并定义 `__all__`，让外部可以直接 `from app.services import create_ticket`；
- 为什么这里保持空导入：
  1. 避免不同子服务之间或与路由层之间出现隐式循环导入（Circular Import）；
  2. 避免导入任意一个小工具函数时把 `pypdf`、`openai` 等重型第三方依赖一并提前加载，保持按需导入与依赖路径清晰。
"""
