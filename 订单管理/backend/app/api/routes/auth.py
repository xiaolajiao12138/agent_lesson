"""登录认证与当前用户身份解析模块。

【模块作用】
- 提供用户登录签发令牌（`POST /auth/login`）和查询当前登录身份（`GET /auth/me`）接口。
- 导出可复用的 FastAPI 依赖函数 `get_current_user`，供订单、客服、工单、知识库等所有业务路由统一校验身份。

【鉴权方案对比（类似方法 / 替代方案）】
1. 数据库存储不透明令牌（Opaque Bearer Token，本项目采用）：
   - 登录时生成随机 `tok_<uuid>` 写入 `users.access_token`，每次请求查表验证。
2. 无状态 JWT（JSON Web Token，如 PyJWT + HS256/RS256）：
   - 令牌自带用户 ID 与过期时间并用密钥签名，验签无需查库，但吊销令牌（强制下线/改密失效）需要额外黑名单或 Redis 配合。
3. 服务端 Session + HttpOnly Cookie：
   - 浏览器自动携带 Cookie，防 XSS 窃取能力更好，但在前后端分离跨域或移动端/CLI 调试时不如 Bearer Token 直观。
4. FastAPI `OAuth2PasswordBearer` / 全局 ASGI 鉴权中间件：
   - `OAuth2PasswordBearer` 适合标准 OAuth2 表单登录；全局中间件需手动维护白名单路径（如 `/auth/login`、`/docs`）。

【为什么要用这个方法】
- 本项目定位为轻量级 SQLite 订单客服 Agent 学习系统：用户量小、单机部署，查一次 SQLite `users` 表开销微乎其微，
  却省去了 JWT 密钥管理、Refresh Token 续期、Redis 吊销表等复杂度，同时天然支持“重新登录即顶掉旧 Token”的即时失效语义。
"""

import hmac

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from jwt import PyJWTError
from sqlalchemy import select

from ...core.config import Settings
from ...core.jwt import create_access_token, create_refresh_token, decode_token, hash_token
from ...core.security import hash_password, verify_password
from ...db import Database
from ...models.user import User
from ...schemas.auth import LoginInput, LoginResult, RefreshInput, UserView
from ...schemas.base import ApiResponse

auth_router = APIRouter(prefix="/auth", tags=["登录与身份"])


def get_current_user(
    request: Request, session: Database, authorization: str | None = Header(default=None)
) -> User:
    """FastAPI 依赖项：从 HTTP Authorization 请求头解析 Bearer Token 并返回当前登录用户。

    【作用是什么】
    - 统一拦截未登录或凭证失效的请求（直接返回 HTTP 401）。
    - 向业务路由注入数据库里真实的 `User` ORM 实例（含 `id`、`username`、`role`、`tenant_id`），
      彻底杜绝前端伪造身份参数越权操作。

    【类似的方法 / 替代方案】
    - 也可以用 `fastapi.security.HTTPBearer` 自动解析 `Authorization: Bearer <token>` 并在 Swagger UI 生成“小锁”授权按钮；
      或者把用户对象挂到 `request.state.user` 中由中间件注入。
    - 这里直接读取 `Header(default=None)`，逻辑完全显式、无魔法封装，便于学习 HTTP Bearer 认证协议的原始格式。

    【事务注意点】
    - 在 SQLAlchemy 2.0 中，这里执行 `session.scalars(...)` 会在当前请求的 `Session` 上隐式开启一个事务；
      因此下游接口若再写库，可直接复用同一会话，并在适当时机 `commit()`。
    """
    # 严格校验请求头格式必须以 "Bearer " 开头（注意包含空格），符合 RFC 6750 规范。
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录或缺少Bearer Token")
    token = authorization.removeprefix("Bearer ").strip()
    if not token:
        raise HTTPException(status_code=401, detail="登录凭证无效或已过期，请重新登录")
    # 按令牌查询对应用户记录；one_or_none() 确保若存在唯一匹配则返回 User，否则返回 None。
    if token.count(".") == 2:
        try:
            claims = decode_token(
                token, secret=request.app.state.settings.jwt_secret, expected_type="access"
            )
        except PyJWTError as exc:
            raise HTTPException(status_code=401, detail="登录凭证无效或已过期，请重新登录") from exc
        user = session.get(User, claims["sub"])
        if (
            user is None
            or not user.access_token
            or not hmac.compare_digest(user.access_token, token)
        ):
            raise HTTPException(status_code=401, detail="登录凭证无效或已过期，请重新登录")
        return user
    user = session.scalars(select(User).where(User.access_token == token)).one_or_none()
    if user is None:
        raise HTTPException(status_code=401, detail="登录凭证无效或已过期，请重新登录")
    return user


def _issue_token_pair(user: User, settings: Settings) -> LoginResult:
    """为用户签发一对新的 Access / Refresh JWT ,并同步更新数据库令牌字段"""
    access_token = create_access_token(
        user_id=user.id,
        role=user.role,
        tenant_id=user.tenant_id,
        secret=settings.jwt_secret,
        ttl_seconds=settings.access_token_ttl_seconds,
    )
    refresh_token = create_refresh_token(
        user_id=user.id,
        role=user.role,
        tenant_id=user.tenant_id,
        secret=settings.jwt_secret,
        ttl_seconds=settings.refresh_token_ttl_seconds,
    )
    user.access_token = access_token
    user.refresh_token_hash = hash_token(refresh_token)
    user_view = UserView.model_validate(user)
    return LoginResult(
        access_token=access_token,
        refresh_token=refresh_token,
        expires_in=settings.access_token_ttl_seconds,
        user=user_view,
    )


@auth_router.post("/login", response_model=ApiResponse[LoginResult])
def login(payload: LoginInput, session: Database, request: Request) -> ApiResponse[LoginResult]:
    """账号密码登录接口：校验凭据后签发新的随机 Bearer Token 并持久化。

    【作用是什么】
    - 校验用户名与密码，通过后生成新令牌覆盖写入数据库，并返回 `access_token` 及脱敏后的 `UserView`。

    【类似的方法 / 替代方案】
    - 事务边界方面：也可以手动写 `try ... session.commit() except ... session.rollback()`；
      这里使用 `with session.begin():` 上下文管理器，退出代码块时自动提交、遇到异常（含 HTTPException）自动回滚，更简洁且不易遗漏回滚。
    - 密码校验方面：生产环境必须使用 `bcrypt` / `argon2`（如 `passlib`）对密码加盐单向哈希存储和常量时间比对；
      本学习项目采用明文比对以降低演示账号初始化与排错门槛（切勿直接用于公网生产）。
    - 多端登录方面：若需支持手机+电脑同时在线，应单独建 `user_tokens` 表存多条 Token 与过期时间；
      当前在 `User` 表存单列 `access_token`，天然实现“新登录自动覆盖旧令牌”的极简设计。
    """
    # 使用显式事务块，把“查用户 -> 写新 Token -> 构造脱敏视图”包裹在同一个原子事务内。
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = request.app.state.login_limiter.allow(f"{client_ip}:{payload.username}")
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"登录尝试过于频繁，请{retry_after}秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    with session.begin():
        user = session.scalars(select(User).where(User.username == payload.username)).one_or_none()
        # 故意把“用户不存在”和“密码错误”合并为同一条报错提示，防止攻击者通过错误差异枚举有效账号。
        # if user is None or user.password != payload.password:
        #     raise HTTPException(status_code=401, detail="账号或密码错误")
        if user is None:
            raise HTTPException(status_code=401, detail="账号或密码错误")
        ok, needs_upgrade = verify_password(payload.password, user.password)
        if not ok:
            raise HTTPException(status_code=401, detail="账号或密码错误")
        if needs_upgrade:
            user.password = hash_password(payload.password)
        # 使用 uuid4().hex 生成 128 位随机不透明令牌，并加上 tok_ 前缀便于日志识别。
        # token = f"tok_{uuid4().hex}"
        # user.access_token = token
        # # 在事务结束（Session 释放/过期属性）之前完成 Pydantic 视图转换，避免 Detached/Expired 属性再次触发查询。
        # user_view = UserView.model_validate(user)
        settings = request.app.state.settings
        result = _issue_token_pair(user, settings)
    return ApiResponse(data=result)


@auth_router.post("/refresh", response_model=ApiResponse[LoginResult])
def refresh_tokens(
    payload: RefreshInput, session: Database, request: Request
) -> ApiResponse[LoginResult]:
    client_ip = request.client.host if request.client else "unknown"
    allowed, retry_after = request.app.state.refresh_limiter.allow(client_ip)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"刷新令牌过于频繁，请{retry_after}秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    settings = request.app.state.settings
    try:
        claims = decode_token(
            payload.refresh_token, secret=settings.jwt_secret, expected_type="refresh"
        )
    except PyJWTError as exc:
        raise HTTPException(status_code=401, detail="刷新令牌无效或已过期，请重新登录") from exc
    incoming_hash = hash_token(payload.refresh_token)
    with session.begin():
        user = session.get(User, claims["sub"])
        if (
            user is None
            or not user.refresh_token_hash
            or not hmac.compare_digest(user.refresh_token_hash, incoming_hash)
        ):
            raise HTTPException(status_code=401, detail="刷新令牌无效或已过期，请重新登录")
        result = _issue_token_pair(user, settings)
    return ApiResponse(data=result)


@auth_router.get("/me", response_model=ApiResponse[UserView])
def read_me(current_user: User = Depends(get_current_user)) -> ApiResponse[UserView]:
    """获取当前登录用户的公开资料。

    【作用是什么】
    - 供前端页面刷新或初始化时验证本地保存的 Token 是否仍然有效，并同步最新的用户名、角色、租户等信息。
    - 通过 `UserView.model_validate(current_user)` 自动过滤掉 `password`、`access_token` 等敏感数据库字段。
    """
    return ApiResponse(data=UserView.model_validate(current_user))


@auth_router.post("/logout", response_model=ApiResponse[None])
def logout(session: Database, current_user: User = Depends(get_current_user)) -> ApiResponse[None]:
    current_user.access_token = None
    current_user.refresh_token_hash = None
    session.commit()
    return ApiResponse(data=None)
