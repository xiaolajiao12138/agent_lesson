"""公共异常处理器模块：将框架内置异常统一转换为前端 Axios 约定的 `{code, message, data, request_id}` 结构。

【作用是什么】
覆写 FastAPI / Starlette 默认的错误响应格式（默认返回 `{"detail": ...}`），
确保 HTTP 业务异常（401/403/404/409 等）和请求参数校验失败（422）都输出与成功响应结构一致的 JSON。

【类似的方法 / 替代方案】
1. 保持 FastAPI 默认 `{"detail": ...}`，由前端 Axios 拦截器做多种错误格式的兼容判断；
2. 在每个路由函数里手写 `try/except` 自己拼 `JSONResponse`；
3. 自定义业务异常基类 `AppError` 并在中间件中统一捕获。

【为什么要用这个方法】
通过 FastAPI 的 `@app.exception_handler(...)` 集中拦截，路由层只需简洁地 `raise HTTPException(...)`，
前端也只需按一套统一协议读取 `code` 和 `message`，大幅降低前后端联调成本并保证 `request_id` 始终透传。
"""
from fastapi import FastAPI, Request
from fastapi.exceptions import RequestValidationError
from fastapi.responses import JSONResponse
from starlette.exceptions import HTTPException


def register_exception_handlers(app: FastAPI) -> None:
    """向 FastAPI 应用实例注册全局异常处理器（注册阶段仅绑定回调，不会执行处理函数的函数体）。

    【作用是什么】
    为指定 `app` 注册两类高频异常的统一响应器：
    1. `starlette.exceptions.HTTPException`（注意：它同时覆盖 FastAPI 的 `HTTPException` 以及框架自动触发的 404/405）；
    2. `fastapi.exceptions.RequestValidationError`（覆盖路径参数、查询参数、JSON 请求体 Pydantic 校验失败）。

    【类似的方法 / 替代方案】
    - 使用 `app.add_exception_handler(HTTPException, handler)` 函数式注册；
    - 仅捕获 `fastapi.HTTPException`（会漏掉 Starlette 路由层抛出的 404 Not Found / 405 Method Not Allowed）。

    【为什么要用这个方法】
    1. 以函数形式接收 `app` 而不是依赖全局对象，完美适配 `create_app()` 应用工厂模式；
    2. 监听基类 `starlette.exceptions.HTTPException` 可以一网打尽手动抛出的业务异常和框架路由级异常，避免出现格式割裂。
    """
    @app.exception_handler(HTTPException)
    async def http_error(request: Request, exc: HTTPException):
        """处理所有 HTTP 异常，透传状态码与自定义响应头（如 401 的 `WWW-Authenticate`）并包装统一响应体。"""
        return JSONResponse(status_code=exc.status_code, headers=exc.headers,
            content={"code": exc.status_code, "message": str(exc.detail), "data": None,
                     # 使用 getattr 兜底，防止异常发生在 trace_request 中间件赋值 request_id 之前时触发 AttributeError
                     "request_id": getattr(request.state, "request_id", None)})

    @app.exception_handler(RequestValidationError)
    async def validation_error(request: Request, exc: RequestValidationError):
        """处理 Pydantic 请求参数校验失败（422），提取首条错误原因返回友好提示。

        【为什么只取 `exc.errors()[0]`】
        相比直接把 Pydantic 冗长的嵌套错误数组原样暴露给前端弹窗，提取首条 `msg` 拼接为可读提示，
        能让前端直接展示给用户看，避免页面弹出大段 JSON 技术细节。
        """
        first = exc.errors()[0]
        return JSONResponse(status_code=422,
            content={"code": 422, "message": f"参数校验失败：{first['msg']}", "data": None,
                     "request_id": getattr(request.state, "request_id", None)})
