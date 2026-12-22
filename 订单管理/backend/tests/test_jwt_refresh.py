"""第 12 课 JWT 双令牌（Access Token + Refresh Token 轮换）与服务端吊销单元测试。

【作用是什么】
端到端验证 JWT 双 Token 认证体系的全部核心安全边界：
1. 登录签发三段式 JWT `access_token`、`refresh_token` 与 `expires_in`，且数据库仅存 `refresh_token` 的 SHA-256 哈希；
2. 过期 Access Token 访问受保护接口返回 401（驱动前端无感刷新）；
3. 严禁拿 Refresh Token 冒充 Access Token 访问业务接口（防令牌类型混用）；
4. `POST /api/auth/refresh` 执行单次轮换（Refresh Token Rotation）：新双令牌生效，旧 Refresh 与旧 Access 均即刻失效；
5. `POST /api/auth/logout` 同时吊销 Access 与 Refresh 令牌；
6. `POST /api/auth/refresh` 受独立限流器保护，超限返回 HTTP 429 与标准 `Retry-After` 响应头。

【为什么用独立临时 SQLite + Settings 注入 TTL】
通过 `Settings(access_token_ttl_seconds=-1)` 可以 0 秒确定性构造已过期令牌，无需 `time.sleep` 等待，
同时借助真实 FastAPI `TestClient` 校验完整路由、事务与数据库落库状态。
"""

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.jwt import hash_token
from app.core.rate_limit import SlidingwindowLimiter
from app.main import create_app
from app.models.user import User


def _client_for(
    tmp_path,
    *,
    access_ttl: int = 900,
    refresh_ttl: int = 7 * 24 * 3600,
) -> TestClient:
    """为单个测试用例创建独立临时库与自定义 JWT 有效期的 TestClient。"""
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'jwt-refresh.db'}",
        access_token_ttl_seconds=access_ttl,
        refresh_token_ttl_seconds=refresh_ttl,
    )
    return TestClient(create_app(settings))


def test_login_issues_jwt_pair_and_stores_only_refresh_hash(tmp_path):
    """验证登录返回双 JWT 令牌与有效期，数据库只保存 Refresh Token 的 SHA-256 哈希而非明文。"""
    with _client_for(tmp_path, access_ttl=900) as client:
        resp = client.post("/api/auth/login", json={"username": "customer", "password": "123456"})
        assert resp.status_code == 200
        data = resp.json()["data"]

        access_token = data["access_token"]
        refresh_token = data["refresh_token"]
        assert access_token.count(".") == 2
        assert refresh_token.count(".") == 2
        assert access_token != refresh_token
        assert data["expires_in"] == 900
        assert data["token_type"] == "bearer"

        # 验证数据库里存储的是 Refresh Token 的 SHA-256 哈希（64 位十六进制），绝非明文
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            assert user.access_token == access_token
            assert user.refresh_token_hash != refresh_token
            assert user.refresh_token_hash == hash_token(refresh_token)

        # 使用新签发的 Access Token 可正常访问 /api/auth/me
        me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me_resp.status_code == 200
        assert me_resp.json()["data"]["username"] == "customer"


def test_expired_access_token_is_rejected_with_401(tmp_path):
    """验证 Access Token 过期后调用业务接口立即返回 401，为前端无感刷新提供触发信号。"""
    with _client_for(tmp_path, access_ttl=-1) as client:
        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        assert login_resp.status_code == 200
        access_token = login_resp.json()["data"]["access_token"]

        me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {access_token}"})
        assert me_resp.status_code == 401


def test_refresh_token_cannot_be_used_as_access_token(tmp_path):
    """验证令牌类型隔离：拿 Refresh Token 冒充 Bearer Access Token 访问 /me 会被拒绝（401）。"""
    with _client_for(tmp_path) as client:
        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        refresh_token = login_resp.json()["data"]["refresh_token"]

        me_resp = client.get("/api/auth/me", headers={"Authorization": f"Bearer {refresh_token}"})
        assert me_resp.status_code == 401


def test_refresh_rotates_token_pair_and_invalidates_old_tokens(tmp_path):
    """验证 Refresh Token Rotation：刷新后签发全新双令牌，旧 Refresh 重放与旧 Access 均返回 401。"""
    with _client_for(tmp_path) as client:
        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        old_access = login_resp.json()["data"]["access_token"]
        old_refresh = login_resp.json()["data"]["refresh_token"]

        # 使用合法 Refresh Token 换取全新一对令牌
        refresh_resp = client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert refresh_resp.status_code == 200
        new_data = refresh_resp.json()["data"]
        new_access = new_data["access_token"]
        new_refresh = new_data["refresh_token"]

        assert new_access != old_access
        assert new_refresh != old_refresh

        # 新 Access 正常可用
        assert (
            client.get("/api/auth/me", headers={"Authorization": f"Bearer {new_access}"}).status_code
            == 200
        )
        # 旧 Access 已被新令牌顶掉，立即失效
        assert (
            client.get("/api/auth/me", headers={"Authorization": f"Bearer {old_access}"}).status_code
            == 401
        )
        # 旧 Refresh 已被轮换作废，重放攻击立刻返回 401
        replay_resp = client.post("/api/auth/refresh", json={"refresh_token": old_refresh})
        assert replay_resp.status_code == 401
        # 拿 Access 调 /refresh 同样返回 401
        wrong_type_resp = client.post("/api/auth/refresh", json={"refresh_token": new_access})
        assert wrong_type_resp.status_code == 401


def test_logout_revokes_both_access_and_refresh_tokens(tmp_path):
    """验证登出后服务端同时清空 Access Token 与 Refresh Token 哈希，两者均不可再使用。"""
    with _client_for(tmp_path) as client:
        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        access_token = login_resp.json()["data"]["access_token"]
        refresh_token = login_resp.json()["data"]["refresh_token"]

        logout_resp = client.post(
            "/api/auth/logout", headers={"Authorization": f"Bearer {access_token}"}
        )
        assert logout_resp.status_code == 200

        assert (
            client.get(
                "/api/auth/me", headers={"Authorization": f"Bearer {access_token}"}
            ).status_code
            == 401
        )
        assert client.post("/api/auth/refresh", json={"refresh_token": refresh_token}).status_code == 401


def test_refresh_endpoint_is_rate_limited_with_429(tmp_path):
    """验证 /api/auth/refresh 受限流保护，高频刷接口返回 HTTP 429 与 Retry-After 响应头。"""
    now = [500.0]
    with _client_for(tmp_path) as client:
        client.app.state.refresh_limiter = SlidingwindowLimiter(
            limit=2, window_seconds=60, clock=lambda: now[0]
        )
        for _ in range(2):
            resp = client.post("/api/auth/refresh", json={"refresh_token": "invalid.jwt.token"})
            assert resp.status_code == 401

        blocked = client.post("/api/auth/refresh", json={"refresh_token": "invalid.jwt.token"})
        assert blocked.status_code == 429
        assert blocked.headers.get("Retry-After") == "60"
