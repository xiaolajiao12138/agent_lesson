"""只验证公共框架，不替学习者编写订单业务接口或业务测试。

- **作用是什么**：
  验证 FastAPI 应用工厂 `create_app()` 所提供的基础设施能力，包括：
  1. 公共业务路由与 Swagger/OpenAPI 文档是否正确注册；
  2. 全局异常处理器与链路追踪中间件（`X-Request-ID`）能否返回前后端约定的统一错误信封；
  3. 业务代码抛出的 `HTTPException` 能否被统一格式化；
  4. 应用关闭（lifespan teardown）时，即使大模型客户端关闭抛错，数据库引擎依然能可靠释放资源。
- **类似的方法 / 替代方案**：
  1. 使用 `httpx.AsyncClient` + `ASGITransport(app=app)` 进行全异步接口测试（需配合 `pytest-asyncio`
     及 `asgi-lifespan` 才能触发生命周期事件）。
  2. 启动真实 `uvicorn` 子进程并用 `requests` 发真实网络请求（开销大、端口易冲突、速度慢）。
- **为什么要用这个方法**：
  使用 FastAPI 官方 `TestClient` 配合 `with TestClient(app) as client:` 上下文管理器，
  既能在同步测试函数中走完完整的 ASGI 路由、中间件、异常处理器和 lifespan 启动/关闭钩子，
  又不需要真正监听端口，执行稳定且速度快。
"""

from fastapi import HTTPException
from fastapi.testclient import TestClient

from app.main import create_app


def test_business_routes_are_registered():
    """已有业务路由应出现在接口文档中。

    - **作用是什么**：
      作为应用装配的冒烟测试（Smoke Test），检查关键接口路径已挂载到 OpenAPI Schema 中，
      且 `/docs` 文档页可正常访问。
    - **类似的方法 / 替代方案**：
      直接遍历 `app.routes` 检查 `Route.path` 属性。
    - **为什么要用这个方法**：
      通过请求真实的 `/openapi.json` 和 `/docs`，不仅能确认路由已注册，还能一并验证
      Pydantic 模型与路由签名没有导致 OpenAPI Schema 生成报错。
    """
    with TestClient(create_app()) as client:
        schema = client.get("/openapi.json").json()
        assert "/api/agent/answer/stream" in schema["paths"]
        assert "/api/auth/login" in schema["paths"]
        assert client.get("/docs").status_code == 200


def test_error_envelope_and_request_id():
    """框架错误必须能被前端 Axios 统一识别。

    - **作用是什么**：
      访问一个不存在的接口路径触发 404，验证响应体严格符合 `{code, message, data, request_id}`
      统一信封格式，且响应体中的 `request_id` 与响应头 `X-Request-ID` 保持一致，便于线上排障。
    - **类似的方法 / 替代方案**：
      单独对异常处理器函数或中间件类做单元测试（手造 `Request` 与 `HTTPException` 对象）。
    - **为什么要用这个方法**：
      中间件写入 `X-Request-ID` 与全局异常处理器组装 `request_id` 之间存在协同关系，
      通过 `TestClient` 端到端发一次真实 404 请求，才能验证两者串联后的实际输出。
    """
    with TestClient(create_app()) as client:
        response = client.get("/api/not-implemented")
        assert response.status_code == 404
        body = response.json()
        assert body["code"] == 404
        assert body["data"] is None
        assert body["request_id"] == response.headers["X-Request-ID"]


def test_framework_handles_business_http_exception():
    """这个临时路由只存在于测试，不会出现在交付的业务 API 中。

    - **作用是什么**：
      验证任意业务路由主动抛出 `HTTPException(409, "状态冲突")` 时，全局异常处理器能够保留
      原始状态码和中文错误提示并封装为 JSON 响应。
    - **类似的方法 / 替代方案**：
      调用某个真实业务接口并刻意构造 409 冲突场景（耦合具体业务逻辑，业务改动会导致框架测试脆弱）。
    - **为什么要用这个方法**：
      向本次测试专属的 `app` 实例动态挂载一个 `/_test-only` 临时路由，可以完全解耦具体业务表与
      前置数据准备，精准测试框架层异常处理逻辑本身。
    """
    app = create_app()

    @app.get("/_test-only")
    def test_only():
        raise HTTPException(409, "状态冲突")

    with TestClient(app) as client:
        response = client.get("/_test-only")
        assert response.status_code == 409
        assert response.json()["message"] == "状态冲突"


def test_engine_cleanup_even_if_model_client_close_fails(monkeypatch):
    """验证应用关闭时即使大模型客户端 `close()` 抛异常，数据库引擎 `dispose()` 仍会执行。

    - **作用是什么**：
      测试 FastAPI `lifespan` 清理阶段的异常安全（`try ... finally` 资源释放保证）：
      构造一个关闭必抛 `RuntimeError("close failed")` 的桩对象 `BrokenClient`，同时在内存数据库
      引擎的 `dispose()` 上加一个轻量级“间谍（Spy）”包装函数记录是否被调用，确认异常正常冒泡
      的同时数据库连接池不会泄漏。
    - **类似的方法 / 替代方案**：
      1. 使用 `unittest.mock.MagicMock(wraps=engine.dispose)` 和 `AsyncMock(side_effect=RuntimeError(...))`。
      2. 使用 `with TestClient(app):` 触发 lifespan（但部分情况下异常包装层级不如直接进入
         `app.router.lifespan_context(app)` 直观可控）。
    - **为什么要用这个方法**：
      - 这里使用 SQLite 内存库 `sqlite:///:memory:`，因为本用例不需要跨连接持久化数据，只需验证
        `engine.dispose()` 被调用；
      - 手写极简桩类 `BrokenClient` + `disposed` 列表记录比 `AsyncMock` 更直观易读；
      - 直接用 `asyncio.run` 驱动 `app.router.lifespan_context(app)`，精准聚焦 lifespan 的退出清理逻辑。
    """
    import asyncio
    import pytest
    import app.main as main_module
    from app.core.config import Settings
    from sqlalchemy import create_engine

    # 轻量级 Spy：拦截真实 engine.dispose()，先记录已调用，再执行原本的资源释放逻辑
    disposed = []
    engine = create_engine("sqlite:///:memory:")
    original_dispose = engine.dispose
    def dispose():
        disposed.append(True)
        original_dispose()
    monkeypatch.setattr(engine, "dispose", dispose)
    monkeypatch.setattr(main_module, "build_engine", lambda settings: engine)

    # 轻量级故障注入桩（Fault Injection Stub）：模拟大模型异步客户端关闭时发生异常
    class BrokenClient:
        async def close(self):
            raise RuntimeError("close failed")

    monkeypatch.setattr(main_module, "create_async_openai_client", lambda settings: BrokenClient())
    app = main_module.create_app(Settings(openai_api_key="unit-test-not-real", openai_model="test"))

    async def run_lifespan():
        async with app.router.lifespan_context(app):
            pass

    # 既要确认原始关闭错误没有被吞掉，又要确认 finally 中的 engine.dispose() 确实执行了一次
    with pytest.raises(RuntimeError, match="close failed"):
        asyncio.run(run_lifespan())
    assert disposed == [True]
