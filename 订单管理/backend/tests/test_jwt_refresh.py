"""第 12 课：JWT 双 Token 签发、过期校验、防类型混用、单次轮换、登出吊销与限流单元测试。

【作用是什么】
验证升级为双 JWT（短效 Access Token + 长效 Refresh Token）后的完整认证安全闭环：
1. 登录返回三段式双 JWT 与 `expires_in`，数据库仅存储 `refresh_token` 的 SHA-256 哈希；
2. 过期 Access Token 访问受保护接口返回 401；
3. 令牌类型严格隔离：拿 `refresh_token` 当 Bearer 访问业务接口返回 401，拿 `access_token` 调刷新接口也返回 401；
4. Refresh Token Rotation（单次轮换）：刷新后签发全新双令牌，新 Access 可用，旧 Access 与旧 Refresh 立刻作废；
5. 服务端真登出：调用 `/api/auth/logout` 后清空双令牌，原 Access 与原 Refresh 均立刻返回 401；
6. 刷新接口限流：超出 `refresh_limiter` 窗口阈值时返回 HTTP 429 并附带 `Retry-After` 响应头。

【为什么这样测】
使用独立临时 SQLite 库与 `Settings` 参数覆盖（例如 `access_token_ttl_seconds=-1` 模拟过期），
无需 `time.sleep` 等待即可毫秒级、稳定复现所有时间边界与安全红线。
"""

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.jwt import hash_token
from app.core.rate_limit import SlidingwindowLimiter
from app.main import create_app
from app.models.user import User


def _client_for(tmp_path, **overrides) -> TestClient:
    """为单个测试用例创建独立临时 SQLite 数据库与 FastAPI TestClient。"""
    settings = Settings(
        database_url=f"sqlite:///{tmp_path / 'jwt-refresh.db'}",
        **overrides,
    )
    return TestClient(create_app(settings))


def test_login_issues_jwt_pair_and_stores_refresh_hash(tmp_path):
    """1. 登录返回三段式双 JWT 与 expires_in，数据库仅存 refresh_token 的 SHA-256 哈希。"""
    with _client_for(tmp_path) as client:
        resp = client.post("/api/auth/login", json={"username": "customer", "password": "123456"})
        assert resp.status_code == 200
        data = resp.json()["data"]
        assert data["access_token"].count(".") == 2
        assert data["refresh_token"].count(".") == 2
        assert data["expires_in"] == 900
        assert data["token_type"] == "bearer"

        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            assert user.access_token == data["access_token"]
            assert user.refresh_token_hash != data["refresh_token"]
            assert user.refresh_token_hash == hash_token(data["refresh_token"])


def test_expired_access_token_returns_401(tmp_path):
    """2. Access Token 过期后，访问受保护接口返回 401。"""
    with _client_for(tmp_path, access_token_ttl_seconds=-1) as client:
        login_data = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        ).json()["data"]
        me_resp = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {login_data['access_token']}"},
        )
        assert me_resp.status_code == 401


def test_token_type_confusion_is_rejected(tmp_path):
    """3. 防类型混用：Refresh 不能当 Access 调业务接口，Access 也不能冒充 Refresh 调刷新接口。"""
    with _client_for(tmp_path) as client:
        login_data = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        ).json()["data"]

        # 拿 refresh_token 冒充 Bearer 访问 /api/auth/me -> 401
        me_resp = client.get(
            "/api/auth/me",
            headers={"Authorization": f"Bearer {login_data['refresh_token']}"},
        )
        assert me_resp.status_code == 401

        # 拿 access_token 冒充 refresh_token 调用 /api/auth/refresh -> 401
        refresh_resp = client.post(
            "/api/auth/refresh",
            json={"refresh_token": login_data["access_token"]},
        )
        assert refresh_resp.status_code == 401


def test_refresh_rotates_tokens_and_invalidates_old_pair(tmp_path):
    """4. 单次轮换：刷新签发全新双 Token，新 Access 可用，旧 Access 与旧 Refresh 均立刻作废。"""
    with _client_for(tmp_path) as client:
        old_data = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        ).json()["data"]

        refresh_resp = client.post(
            "/api/auth/refresh",
            json={"refresh_token": old_data["refresh_token"]},
        )
        assert refresh_resp.status_code == 200
        new_data = refresh_resp.json()["data"]
        assert new_data["access_token"].count(".") == 2
        assert new_data["refresh_token"].count(".") == 2
        assert new_data["access_token"] != old_data["access_token"]
        assert new_data["refresh_token"] != old_data["refresh_token"]
        assert new_data["expires_in"] == 900

        # 新 Access 正常访问 /api/auth/me
        assert (
            client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {new_data['access_token']}"},
            ).status_code
            == 200
        )
        # 旧 Access 已被顶掉失效
        assert (
            client.get(
                "/api/auth/me",
                headers={"Authorization": f"Bearer {old_data['access_token']}"},
            ).status_code
            == 401
        )
        # 旧 Refresh 再次刷新返回 401（防止重放）
        assert (
            client.post(
                "/api/auth/refresh",
                json={"refresh_token": old_data["refresh_token"]},
            ).status_code
            == 401
        )


def test_logout_revokes_both_access_and_refresh_tokens(tmp_path):
    """5. 服务端登出后同时清空 Access 与 Refresh，原双令牌均立刻失效。"""
    with _client_for(tmp_path) as client:
        data = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        ).json()["data"]
        headers = {"Authorization": f"Bearer {data['access_token']}"}

        assert client.post("/api/auth/logout", headers=headers).status_code == 200
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            assert user.access_token is None
            assert user.refresh_token_hash is None

        assert client.get("/api/auth/me", headers=headers).status_code == 401
        assert (
            client.post(
                "/api/auth/refresh",
                json={"refresh_token": data["refresh_token"]},
            ).status_code
            == 401
        )


def test_refresh_rate_limit_returns_429_with_retry_after(tmp_path):
    """6. 刷新接口超出滑动窗口限流后返回 429 并携带 Retry-After 响应头。"""
    with _client_for(tmp_path) as client:
        client.app.state.refresh_limiter = SlidingwindowLimiter(limit=2, window_seconds=60)
        assert (
            client.post("/api/auth/refresh", json={"refresh_token": "bad-token"}).status_code == 401
        )
        assert (
            client.post("/api/auth/refresh", json={"refresh_token": "bad-token"}).status_code == 401
        )
        blocked = client.post("/api/auth/refresh", json={"refresh_token": "bad-token"})
        assert blocked.status_code == 429
        assert int(blocked.headers["Retry-After"]) >= 1
