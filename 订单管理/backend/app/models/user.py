"""用户账号与鉴权数据模型（映射表 `users`）。

【作用是什么】
存储系统内的登录账号、角色（`customer` / `admin`）、所属租户 `tenant_id` 以及当前有效的
`access_token`，支撑登录校验、基于角色的访问控制（RBAC）与多租户数据隔离。

【类似的方法 / 替代方案】
1. 无状态 JWT（JSON Web Token）：令牌本身携带签名与过期时间，数据库不存 `access_token` 字段（缺点是服务端难以主动即时吊销）；
2. 独立会话/令牌表（`user_tokens`）或 Redis 存储多端登录 Token（支持同一账号在电脑/手机同时在线与独立登出）；
3. 密码安全增强：生产环境通常会用 `bcrypt` / `argon2` 加盐哈希存储 `password_hash` 而非演示明文密码。

【为什么要用这个方法】
将 `access_token` 直接落在 `users` 表并加索引（`index=True`）：
- 每次请求校验 `Authorization: Bearer <token>` 时只需一次主键/索引查询即可拿到完整 `User` 对象，且支持登出或重登立即失效旧令牌；
- 在教学与单实例演示场景下，不引入 Redis 与复杂密钥轮换机制即可清晰演示完整的 Bearer Token 鉴权闭环。
"""

from sqlalchemy import String
from sqlalchemy.orm import Mapped, mapped_column

from ..db import Base


class User(Base):
    """系统用户 ORM 模型（映射表 `users`）。

    【字段与索引说明】
    - `id`：用户唯一主键，被工单（`tickets.customer_id`）与会话（`agent_conversations.user_id`）外键引用；
    - `username`：登录账号，设 `unique=True, index=True` 保证账号不重复并加速登录查库；
    - `password`：演示环境登录口令（对外返回用户信息时由 `UserView` Schema 自动过滤，绝不序列化给前端）；
    - `name`：用户真实/显示姓名；
    - `role`：角色标识（`customer` 普通客户 / `admin` 店铺管理员），决定可访问接口与数据范围；
    - `tenant_id`：租户/店铺标识（如 `shop_01`），实现多租户逻辑隔离；
    - `access_token`：当前登录签发的 Bearer 令牌，未登录或登出后为 `None`，建索引加速鉴权依赖查询。
    """

    __tablename__ = "users"
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    username: Mapped[str] = mapped_column(String(64), unique=True, index=True)
    password: Mapped[str] = mapped_column(String(128))
    name: Mapped[str] = mapped_column(String(64))
    role: Mapped[str] = mapped_column(String(32))
    tenant_id: Mapped[str] = mapped_column(String(64))
    access_token: Mapped[str | None] = mapped_column(String(512), index=True, default=None)
    refresh_token_hash: Mapped[str | None] = mapped_column(String(128), default=None)
