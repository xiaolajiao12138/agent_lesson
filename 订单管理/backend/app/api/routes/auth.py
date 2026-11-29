from uuid import uuid4

from fastapi import APIRouter, Depends, Header, HTTPException
from sqlalchemy import select

from ...db import Database
from ...models.user import User
from ...schemas.auth import LoginInput, LoginResult, UserView
from ...schemas.base import ApiResponse

auth_router = APIRouter(prefix="/auth", tags=["登录与身份"])


def get_current_user(session: Database, authorization: str | None = Header(default=None)) -> User:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="未登录或缺少Bearer Token")
    token = authorization.removeprefix("Bearer ").strip()
    user = session.scalars(select(User).where(User.access_token == token)).one_or_none()
    if user is None:
        raise HTTPException(status_code=401, detail="登录凭证无效或已过期，请重新登录")
    return user


@auth_router.post("/login", response_model=ApiResponse[LoginResult])
def login(payload: LoginInput, session: Database) -> ApiResponse[LoginResult]:
    with session.begin():
        user = session.scalars(select(User).where(User.username == payload.username)).one_or_none()
        if user is None or user.password != payload.password:
            raise HTTPException(status_code=401, detail="账号或密码错误")
        token = f"tok_{uuid4().hex}"
        user.access_token = token
        user_view = UserView.model_validate(user)
    return ApiResponse(data=LoginResult(access_token=token, user=user_view))


@auth_router.get("/me", response_model=ApiResponse[UserView])
def read_me(current_user: User = Depends(get_current_user)) -> ApiResponse[UserView]:
    return ApiResponse(data=UserView.model_validate(current_user))
