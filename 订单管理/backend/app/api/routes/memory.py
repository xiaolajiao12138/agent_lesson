"""用户长期记忆管理中心 REST 路由（`/api/memories`）。

【权限与安全契约】
- 所有接口强制通过 `Depends(get_current_user)` 从登录凭证解析用户身份与租户 ID；
- 长期记忆严格按个人（`tenant_id + user_id`）隔离，包括管理员之间（如 `admin` 与 `super`）也完全隔离；
- 清空全部记忆接口强制要求查询参数 `confirm=true` 二次确认，防止误触发破坏性删除。
"""

from fastapi import APIRouter, Depends, HTTPException, Query, Request

from ...db import Database
from ...models.user import User
from ...schemas.base import ApiResponse
from ...schemas.memory import (
    MemoryClearResult,
    MemoryCreateInput,
    MemoryOverviewResult,
    MemorySettingInput,
    MemorySettingResult,
    MemoryUpdateInput,
    UserMemoryItem,
)
from ...services.memory import (
    clear_user_memories,
    delete_user_memory_by_id,
    is_user_memory_enabled,
    list_user_memories,
    set_user_memory_enabled,
    update_user_memory_by_id,
    upsert_user_memory,
)
from .auth import get_current_user

memory_router = APIRouter(prefix="/memories", tags=["用户长期记忆"])


@memory_router.get("", response_model=ApiResponse[MemoryOverviewResult])
def get_my_memories(
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[MemoryOverviewResult]:
    """查看当前登录用户的长期记忆开关状态与已保存记忆列表。"""
    enabled = is_user_memory_enabled(
        session, current_user, getattr(request.app.state, "settings", None)
    )
    items = list_user_memories(session, current_user)
    return ApiResponse(data=MemoryOverviewResult(memory_enabled=enabled, items=items))


@memory_router.put("/settings", response_model=ApiResponse[MemorySettingResult])
def update_my_memory_settings(
    payload: MemorySettingInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[MemorySettingResult]:
    """开启或关闭当前登录用户的长期记忆功能（关闭时保留已有记忆数据不删除）。"""
    result = set_user_memory_enabled(session, current_user, payload.memory_enabled)
    return ApiResponse(data=result)


@memory_router.post("", response_model=ApiResponse[UserMemoryItem])
def create_my_memory(
    payload: MemoryCreateInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[UserMemoryItem]:
    """手动新增（或对相同业务键幂等更新）当前登录用户的一条长期偏好记忆。"""
    try:
        item, _changed = upsert_user_memory(
            session,
            current_user,
            payload.memory_key,
            payload.memory_value,
            memory_type=payload.memory_type,
            source="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(data=item)


@memory_router.put("/{memory_id}", response_model=ApiResponse[UserMemoryItem])
def update_my_memory(
    memory_id: str,
    payload: MemoryUpdateInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[UserMemoryItem]:
    """按 ID 与乐观锁版本号编辑当前登录用户的单条长期记忆。"""
    try:
        item = update_user_memory_by_id(
            session,
            current_user,
            memory_id.strip(),
            payload.memory_value,
            payload.version,
            source="manual",
        )
    except ValueError as exc:
        raise HTTPException(status_code=422, detail=str(exc)) from exc
    return ApiResponse(data=item)


@memory_router.delete("/{memory_id}", response_model=ApiResponse[None])
def delete_my_single_memory(
    memory_id: str,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[None]:
    """按 ID 删除当前登录用户的单条长期记忆。"""
    delete_user_memory_by_id(session, current_user, memory_id.strip())
    return ApiResponse(data=None)


@memory_router.delete("", response_model=ApiResponse[MemoryClearResult])
def clear_all_my_memories(
    session: Database,
    confirm: bool = Query(default=False, description="必须显式传入 confirm=true 二次确认后才允许清空全部记忆"),
    current_user: User = Depends(get_current_user),
) -> ApiResponse[MemoryClearResult]:
    """清空当前登录用户的全部长期记忆（必须携带 `confirm=true` 二次确认）。"""
    if not confirm:
        raise HTTPException(status_code=400, detail="清空全部长期记忆需要二次确认（confirm=true）")
    deleted_count = clear_user_memories(session, current_user)
    return ApiResponse(data=MemoryClearResult(deleted_count=deleted_count))
