"""第 4 课滑动窗口限流（Sliding Window Rate Limiter）与 HTTP 429 单元测试。

【作用是什么】
从底层算法到真实 HTTP 路由全链路验证限流防刷机制：
1. `SlidingwindowLimiter` 滑动窗口计数、多 Key 隔离、`Retry-After` 精准计算与窗口滑出自动恢复；
2. 登录接口 `POST /api/auth/login` 按 `IP:username` 组合键防撞库（超限返回 429 + `Retry-After`，且不误伤其他账号）；
3. 流式大模型接口 `POST /api/agent/answer/stream` 按 `current_user.id` 限流（在打开 SSE 流和消耗 Token 前即返回标准 429 JSON 错误包）。

【类似的方法 / 替代方案】
- 用 `time.sleep(60)` 真实等待窗口过期（单测跑 1 分钟极慢且易因系统调度抖动失败）；
- 用 `freezegun` 等第三方时间冻结库篡改全局系统时钟（对 `time.monotonic()` 往往无效且副作用大）。

【为什么要用这个方法】
利用 `SlidingwindowLimiter(..., clock=lambda: now[0])` 的依赖注入时钟，把时间变成测试里可控的普通浮点数：
- 0.01 秒即可精确验证“60 秒窗口滑出后恢复放行”和“精确剩余秒数 `Retry-After`”，100% 确定性且零第三方测试依赖。
"""

from fastapi.testclient import TestClient

from app.core.config import Settings
from app.core.rate_limit import SlidingwindowLimiter
from app.main import create_app


def _client_for(tmp_path) -> TestClient:
    """为单个限流测试构造独立临时 SQLite 数据库与 FastAPI TestClient。"""
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'rate-limit.db'}")
    return TestClient(create_app(settings))


def test_sliding_window_limiter_blocks_and_recovers_with_fake_clock():
    """验证滑动窗口核心算法：超限返回精确等待秒数、不同 Key 互不干扰、窗口滑出后恢复放行。"""
    now = [100.0]
    limiter = SlidingwindowLimiter(limit=2, window_seconds=10, clock=lambda: now[0])

    # t=100, t=102 连续放行 2 次（达到上限）
    assert limiter.allow("u1") == (True, 0)
    now[0] += 2
    assert limiter.allow("u1") == (True, 0)

    # t=103 第 3 次被拦：最早记录在 t=100，将于 t=110 过期，故需等待 ceil(110 - 103) = 7 秒
    now[0] += 1
    assert limiter.allow("u1") == (False, 7)

    # 不同用户 Key 独立计数，不受 u1 影响
    assert limiter.allow("u2") == (True, 0)

    # 拨快 7 秒到 t=110（t=100 的旧记录刚好滑出窗口 <= cutoff），u1 恢复放行
    now[0] += 7
    assert limiter.allow("u1") == (True, 0)


def test_login_rate_limit_returns_429_with_retry_after_and_isolates_accounts(tmp_path):
    """验证登录接口超限返回 HTTP 429 与标准 Retry-After 头，不锁死其他账号且过窗恢复。"""
    now = [1000.0]
    with _client_for(tmp_path) as client:
        # 注入可控假时钟的小配额限流器，无需真实等待 60 秒
        client.app.state.login_limiter = SlidingwindowLimiter(
            limit=2, window_seconds=60, clock=lambda: now[0]
        )

        # 对 customer 连续尝试 2 次错误密码（前 2 次放行进入密码校验 -> 401）
        for _ in range(2):
            resp = client.post(
                "/api/auth/login", json={"username": "customer", "password": "wrong"}
            )
            assert resp.status_code == 401

        # 第 3 次立刻被限流拦截，返回标准 429 与 Retry-After 响应头
        blocked = client.post(
            "/api/auth/login", json={"username": "customer", "password": "wrong"}
        )
        assert blocked.status_code == 429
        assert blocked.headers.get("Retry-After") == "60"
        assert blocked.json()["code"] == 429
        assert "频繁" in blocked.json()["message"]

        # 组合键 IP:username 隔离：此时同 IP 登录 admin 不受 customer 被限流的影响
        admin_resp = client.post(
            "/api/auth/login", json={"username": "admin", "password": "123456"}
        )
        assert admin_resp.status_code == 200

        # 将假时钟推进 61 秒后，customer 窗口滑出恢复，可正常登录
        now[0] += 61
        recovered = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        assert recovered.status_code == 200


def test_stream_rate_limit_blocks_before_sse_and_recovers(tmp_path):
    """验证流式问答接口按用户限流：超限时在开启 SSE 流前直接返回标准 HTTP 429 JSON 错误包。"""
    now = [2000.0]
    with _client_for(tmp_path) as client:
        # 挂载占位模型客户端（“转人工”快捷口令不会发真实外部请求），并替换可控限流器
        client.app.state.llm_client = object()
        client.app.state.stream_limiter = SlidingwindowLimiter(
            limit=2, window_seconds=60, clock=lambda: now[0]
        )

        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        token = login_resp.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 前 2 次流式提问正常放行
        for _ in range(2):
            resp = client.post(
                "/api/agent/answer/stream", json={"message": "转人工"}, headers=headers
            )
            assert resp.status_code == 200

        # 第 3 次触发限流，在进入 StreamingResponse 之前返回标准 429 + Retry-After
        blocked = client.post(
            "/api/agent/answer/stream", json={"message": "转人工"}, headers=headers
        )
        assert blocked.status_code == 429
        assert blocked.headers.get("Retry-After") == "60"
        assert blocked.json()["code"] == 429

        # 推进 61 秒后恢复放行
        now[0] += 61
        recovered = client.post(
            "/api/agent/answer/stream", json={"message": "转人工"}, headers=headers
        )
        assert recovered.status_code == 200
