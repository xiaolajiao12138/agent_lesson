from typing import Literal

from pydantic import BaseModel, ConfigDict, Field


class LoginInput(BaseModel):
    # 禁止前端多传未知字段
    model_config = ConfigDict(extra="forbid")
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=128)


class UserView(BaseModel):
    # 允许直接从SQLAlchemy的user对象读取属性，且只保留下面的五个字段，自动过滤掉password
    model_config = ConfigDict(from_attributes=True)
    id: str
    username: str
    name: str
    role: Literal["customer", "admin"]
    tenant_id: str


class LoginResult(BaseModel):
    access_token: str
    token_type: str = "bearer"
    user: UserView
