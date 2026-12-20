"""身份认证与用户信息视图的 Pydantic Schema 定义。

【作用是什么】
定义登录接口的入参校验模型（`LoginInput`）、对外安全展示的用户信息模型（`UserView`）
以及标准 OAuth2 Bearer 风格的登录返回载荷（`LoginResult`）。

【类似的方法 / 替代方案】
1. 使用 FastAPI 内置的 `OAuth2PasswordRequestForm`（接收 `application/x-www-form-urlencoded` 表单提交）；
2. 直接把 ORM `User` 转成字典再手动 `del data["password"]` 剔除敏感字段。

【为什么要用这个方法】
1. 现代前后端分离项目普遍采用 JSON 请求体（`LoginInput`）配合 Axios，比传统表单提交更统一直观；
2. 采用“白名单投影视图”`UserView` + `from_attributes=True`，显式列出允许暴露的 5 个安全字段，
   比黑名单手动删字段安全得多——哪怕未来给 `User` 表新增了 `secret_key`、`password_salt` 等敏感列，
   也绝不会意外泄露到前端响应中。
"""

from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LoginInput(BaseModel):
    """账号密码登录请求入参模型。

    【作用是什么】
    校验登录表单中的 `username` 与 `password` 非空且不超长，并通过 `extra="forbid"` 拒绝多余未知字段。
    """

    # 禁止前端多传未知字段（防止误传 role/tenant_id 等字段引发困惑或越权试探）
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class UserView(BaseModel):
    """对外安全暴露的用户视图模型（白名单投影）。

    【作用是什么】
    允许直接从 SQLAlchemy 的 `User` 对象读取属性，且只保留下面五个公开字段，
    自动过滤掉 `password` 与 `access_token` 等敏感列；同时用 `Literal["customer", "admin"]`
    严格校验角色枚举，及早拦截数据库脏数据（如早期拼写错误）。
    """

    # 允许直接从SQLAlchemy的user对象读取属性，且只保留下面的五个字段，自动过滤掉password
    model_config = ConfigDict(from_attributes=True)
    id: str
    username: str
    name: str
    role: Literal["customer", "admin"]
    tenant_id: str


class LoginResult(BaseModel):
    """登录或刷新成功返回的令牌与用户信息组合模型。

    【作用是什么】
    遵循 OAuth2 Bearer 响应惯例，返回短效 `access_token`、长效 `refresh_token`、
    访问令牌有效期 `expires_in`（秒）、`token_type="bearer"` 以及当前登录用户的 `UserView`，
    让前端一次登录或刷新即可同步更新双令牌与用户角色/姓名，无需再发第二次 `/me` 请求。
    """

    access_token: str
    refresh_token: str
    expires_in: int
    token_type: str = "bearer"
    user: UserView


class RefreshInput(BaseModel):
    """使用刷新令牌换取新双令牌的请求入参模型。

    【作用是什么】
    仅接收 `refresh_token` 并做非空与最大长度校验，通过 `extra="forbid"` 拒绝多余字段，
    避免客户端误传未知参数或把过长垃圾数据送入验签与哈希流程。
    """

    model_config = ConfigDict(extra="forbid")
    refresh_token: str = Field(min_length=1, max_length=1024)
