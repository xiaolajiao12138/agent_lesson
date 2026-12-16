"""第 3 课认证密码安全与服务端登出单元测试。

【作用是什么】
全面验证密码加盐慢哈希（PBKDF2-SHA256）、中文/特殊字符错误口令防崩溃、新库默认种子账号密文初始化、
老数据库遗留明文账号的零停机平滑升级（Lazy Migration），以及 `POST /api/auth/logout` 服务端即时吊销 Token 闭环。

【类似的方法 / 替代方案】
1. 仅用 Swagger UI / 前端页面手动点一遍登录和登出（难以核实数据库里存的是否为随机盐密文，也难以覆盖老明文自动升级分支）；
2. 用 `unittest.mock` 伪造数据库 Session（无法测出 SQLAlchemy 事务提交、脏检查写回与列长度约束等真实持久化行为）。

【为什么要用这个方法】
使用 `pytest` 内置的 `tmp_path` 隔离临时 SQLite 文件，结合 FastAPI `TestClient` 走真实 HTTP 路由与完整 `lifespan` 生命周期：
- 既不会污染本地开发库 `backend/data/orders.db`；
- 又能在同一次测试中同时校验 HTTP 状态码与数据库真实落库内容，确保密码安全改造 100% 生效。
"""

from fastapi.testclient import TestClient
from sqlalchemy import select

from app.core.config import Settings
from app.core.security import hash_password, verify_password
from app.main import create_app
from app.models.user import User


def _client_for(tmp_path) -> TestClient:
    """为单个测试用例创建独立临时 SQLite 数据库与 FastAPI TestClient。"""
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'auth-security.db'}")
    return TestClient(create_app(settings))


def test_password_hash_uses_random_salt_and_handles_unicode():
    """验证相同密码每次加密的随机盐与密文都不同，且输入中文错误密码不会触发 TypeError。

    - **作用是什么**：直接单元测试 `security.py` 的核心加盐哈希与常量时间比对函数，
      确保密文长度不超过 `users.password` 的 `String(128)` 列上限。
    - **为什么这样测**：函数级单测零 HTTP 开销，能毫秒级锁定密码学格式、随机盐与非 ASCII 字符边界。
    """
    h1 = hash_password("123456")
    h2 = hash_password("123456")

    assert h1 != h2
    assert h1.startswith("pbkdf2_sha256$")
    assert len(h1) <= 128
    assert verify_password("123456", h1) == (True, False)
    assert verify_password("123456", h2) == (True, False)
    assert verify_password("wrong", h1) == (False, False)
    # 历史明文兼容分支使用 UTF-8 字节传给 hmac.compare_digest，输入中文密码也不应抛 TypeError
    assert verify_password("中文密码", "123456") == (False, False)


def test_seed_users_store_hashed_passwords_and_can_login(tmp_path):
    """验证首次启动初始化的默认账号在数据库中已以加盐哈希存储，且可用原口令正常登录。

    - **作用是什么**：检验 `main.py` 的 `lifespan` 种子账号逻辑已消灭明文 `"123456"`，
      并能与 `POST /api/auth/login` 顺利闭环签发 `tok_` 令牌。
    """
    with _client_for(tmp_path) as client:
        with client.app.state.sessions() as session:
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            assert customer.password != "123456"
            assert admin.password != "123456"
            assert customer.password.startswith("pbkdf2_sha256$")
            assert admin.password.startswith("pbkdf2_sha256$")
            # 两个默认账号初始口令相同，但因随机盐不同，数据库密文必须不同
            assert customer.password != admin.password

        resp = client.post("/api/auth/login", json={"username": "customer", "password": "123456"})
        assert resp.status_code == 200
        assert resp.json()["data"]["access_token"].startswith("tok_")


def test_legacy_plaintext_password_upgrades_on_login(tmp_path):
    """验证老数据库历史明文账号的渐进式平滑迁移（Lazy Migration）机制。

    - **作用是什么**：
      1. 输错密码时返回 401，且绝不误改数据库中的原始密码；
      2. 输对密码登录成功后，数据库里的旧明文自动在事务内静默升级为 `pbkdf2_sha256$` 加盐哈希；
      3. 升级后再次登录无需再触发升级（`verify_password` 返回 `(True, False)`）。
    """
    with _client_for(tmp_path) as client:
        with client.app.state.sessions() as session:
            with session.begin():
                session.add(
                    User(
                        id="u-legacy-01",
                        username="legacy_user",
                        password="old-plain-password",
                        name="历史老用户",
                        role="customer",
                        tenant_id="shop_01",
                    )
                )

        # 1. 输错密码：拒绝登录，且库中旧明文保持原样
        bad_resp = client.post(
            "/api/auth/login", json={"username": "legacy_user", "password": "wrong"}
        )
        assert bad_resp.status_code == 401
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "legacy_user")).one()
            assert user.password == "old-plain-password"

        # 2. 输对密码：登录成功，并自动升级为哈希密文
        ok_resp = client.post(
            "/api/auth/login", json={"username": "legacy_user", "password": "old-plain-password"}
        )
        assert ok_resp.status_code == 200
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "legacy_user")).one()
            assert user.password != "old-plain-password"
            assert user.password.startswith("pbkdf2_sha256$")
            assert verify_password("old-plain-password", user.password) == (True, False)


def test_logout_revokes_token_on_server(tmp_path):
    """验证服务端真登出：调用 `/api/auth/logout` 后立即清空数据库令牌，原 Token 再访问受保护接口返回 401。

    - **作用是什么**：防止“仅前端删本地存储、但已泄露 Token 在后端依然有效”的伪登出风险；
      同时确认未携带 Token 调用登出接口会被 `get_current_user` 拦截返回 401。
    """
    with _client_for(tmp_path) as client:
        # 未登录调用登出返回 401
        assert client.post("/api/auth/logout").status_code == 401

        login_resp = client.post(
            "/api/auth/login", json={"username": "customer", "password": "123456"}
        )
        assert login_resp.status_code == 200
        token = login_resp.json()["data"]["access_token"]
        headers = {"Authorization": f"Bearer {token}"}

        # 登出前 Token 正常有效
        assert client.get("/api/auth/me", headers=headers).status_code == 200

        # 执行服务端登出
        logout_resp = client.post("/api/auth/logout", headers=headers)
        assert logout_resp.status_code == 200
        assert logout_resp.json()["data"] is None

        # 确认数据库中 access_token 已被清空为 None
        with client.app.state.sessions() as session:
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            assert customer.access_token is None

        # 登出后拿原 Token 再次访问受保护接口立刻返回 401
        assert client.get("/api/auth/me", headers=headers).status_code == 401
