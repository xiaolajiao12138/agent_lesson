import hashlib
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

import jwt

JWT_ALGORITHM = "HS256"
TokenKind = Literal["access", "refresh"]


def hash_token(token: str) -> str:
    return hashlib.sha256(token.encode("utf-8")).hexdigest()


def _create_token(
    *, user_id: str, role: str, tenant_id: str, token_type: TokenKind, secret: str, ttl_seconds: int
) -> str:
    now = datetime.now(timezone.utc)
    payload = {
        "sub": user_id,  # suject:用户唯一主键
        "role": role,  # 角色快照（仅作辅助信息，真实权限仍以数据库为准）
        "tenant_id": tenant_id,  # 租户标识
        "type": token_type,  # 关键防混用：严格区分 “access” 和 “refresh”
        "jti": uuid4().hex,  # JWT id:保证同一秒内连续签发的两张令牌也绝不重复
        "iat": int(now.timestamp()),  # Issued At :签发时间戳
        "exp": int((now + timedelta(seconds=ttl_seconds)).timestamp()),  # Expiration:过期时间戳
    }
    return jwt.encode(payload, secret, algorithm=JWT_ALGORITHM)


def create_access_token(
    *, user_id: str, role: str, tenant_id: str, secret: str, ttl_seconds: int
) -> str:
    return _create_token(
        user_id=user_id,
        role=role,
        tenant_id=tenant_id,
        token_type="access",
        secret=secret,
        ttl_seconds=ttl_seconds,
    )


def create_refresh_token(
    *, user_id: str, role: str, tenant_id: str, secret: str, ttl_seconds: int
) -> str:
    return _create_token(
        user_id=user_id,
        role=role,
        tenant_id=tenant_id,
        token_type="refresh",
        secret=secret,
        ttl_seconds=ttl_seconds,
    )


def decode_token(token: str, *, secret: str, expected_type: TokenKind) -> dict:
    payload = jwt.decode(
        token,
        secret,
        algorithms=[JWT_ALGORITHM],
        options={"require": ["sub", "exp", "iat", "type", "jti"]},
    )
    if payload.get("type") != expected_type:
        raise jwt.InvalidTokenError("令牌类型不匹配")
    return payload
