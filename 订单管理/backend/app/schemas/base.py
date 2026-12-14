"""统一成功响应外壳模块：字段与前端 Axios transform 及 `core/errors.py` 错误响应保持完全一致。

【作用是什么】
提供泛型响应包装模型 `ApiResponse[T]`，让所有业务接口只需声明 `response_model=ApiResponse[具体模型]`，
即可自动输出标准的 `{"code": 200, "message": "操作成功", "data": ..., "request_id": ...}` 响应体。

【类似的方法 / 替代方案】
1. 裸 RESTful 风格：接口直接返回业务对象（如 `UserView`），依赖 HTTP 状态码区分成败（前端需自行区分异常与数据）；
2. 非泛型 `data: Any`：写成 `class ApiResponse(BaseModel): data: Any = None`（会丢失 Swagger/OpenAPI 中 `data` 内部字段的文档与出参校验）；
3. Python 3.12+ 原生泛型语法：`class ApiResponse[T](BaseModel): ...`（本项目采用 `Generic[T]` + `TypeVar` 写法以兼容更广泛的 Python 3.10/3.11 环境）。

【为什么要用这个方法】
结合 `pydantic.BaseModel` 与 `typing.Generic[T]`：
- 既满足前端 Axios 响应拦截器统一解包 `res.data.code === 200` 的工程习惯；
- 又让 FastAPI 在 OpenAPI 文档中为每个接口精确展开 `data` 的具体类型结构，并在返回前对业务数据执行自动校验与字段过滤。
"""
from typing import Generic, TypeVar
from pydantic import BaseModel

# 泛型类型变量：代表具体接口返回在 data 字段里的业务载荷类型（如 LoginResult、list[Order] 等）
T = TypeVar("T")


class ApiResponse(BaseModel, Generic[T]):
    """通用 API 统一响应信封模型。

    【字段说明】
    - `code`：业务状态码（默认 200，异常时与 HTTP 状态码对齐）；
    - `message`：面向前端展示或排查的中文提示文案；
    - `data`：泛型业务数据体，无数据或出错时为 `None`；
    - `request_id`：由 `trace_request` 中间件生成的链路追踪编号，便于前后端定位日志。
    """

    code: int = 200
    message: str = "操作成功"
    data: T | None = None
    request_id: str | None = None
