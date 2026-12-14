"""接口数据结构（Pydantic Schema）子包：定义请求入参校验、工具调用参数约束与响应序列化模型。

【作用是什么】
作为 FastAPI 路由层与前端/大模型之间的“契约边界”：
- 对入参执行类型转换、长度限制、白名单枚举与多余字段拦截（`extra="forbid"`）；
- 对出参过滤内部敏感字段（如 `User.password`）并统一输出格式（如 `ApiResponse[T]`、UTC 时区补全）；
- 为大模型 Function Calling（工具调用）自动生成精确的 JSON Schema 描述。

【类似的方法 / 替代方案】
1. 把 SQLAlchemy ORM 模型直接暴露给接口（例如 SQLModel 单类复用）：代码量略少，但极易引发敏感字段泄露
   或“批量赋值漏洞（Mass Assignment）”；
2. Marshmallow / `dataclasses` + `dacite` / 手写 `dict` 校验。

【为什么要用这个方法】
将数据库表模型（`models/`）与接口传输契约（`schemas/`）分离是 FastAPI + Pydantic v2 的核心最佳实践：
既能独立演进数据库结构与对外 API，又能享受 FastAPI 自动生成 OpenAPI/Swagger 文档与 422 参数校验的红利。
"""
