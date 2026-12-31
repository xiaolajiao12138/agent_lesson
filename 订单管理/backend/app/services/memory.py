"""跨会话长期记忆存储服务与 LangGraph `BaseStore` 持久化适配器。

【架构与技术选型说明】
1. 为什么继承 LangGraph 官方 `BaseStore` 实现 `SQLAlchemyMemoryStore`，而非直接使用 `InMemoryStore` 或 `AsyncSqliteStore`：
   - `InMemoryStore` 仅存在于进程内存，后端重启即丢失，仅适合单元测试对照；
   - `langgraph.store.sqlite.AsyncSqliteStore` 使用通用无 Schema 键值表且 `aput` 为盲写覆盖，缺少多租户强列外键、
     来源会话审计列与 `version` 乐观锁并发保护，若再与业务表双写还会引发跨库状态漂移；
   - `SQLAlchemyMemoryStore(BaseStore)` 直接以业务表 `agent_user_memories` 作为单一事实来源（Single Source of Truth）：
     既能通过 `builder.compile(checkpointer=..., store=memory_store)` 原生注入到 LangGraph 节点中按标准 `Namespace` 读写，
     又能与前端记忆管理中心 `/api/memories` REST 接口共享同一套事务、唯一索引与乐观锁冲突保护。
2. 严格的个人级 Namespace 隔离契约：
   - 标准命名空间固定为三元组：`namespace = (current_user.tenant_id, current_user.id, "preferences")`；
   - 即使同一店铺下的 `admin` 与 `super` 均拥有管理员角色，其 `user_id` 不同，Namespace 完全物理隔离，互不可见、不可改。
"""

from collections.abc import Iterable
from datetime import datetime, timezone
from typing import Any
from uuid import uuid4

from fastapi import HTTPException
from langgraph.store.base import (
    BaseStore,
    GetOp,
    InvalidNamespaceError,
    Item,
    ListNamespacesOp,
    Op,
    PutOp,
    Result,
    SearchItem,
    SearchOp,
)
from sqlalchemy import delete, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session, sessionmaker
from starlette.concurrency import run_in_threadpool

from ..core.config import Settings
from ..models.memory import UserMemory, UserMemorySetting
from ..models.user import User
from ..schemas.memory import (
    MEMORY_SOURCE_LABELS,
    MEMORY_TYPE_LABELS,
    MemorySettingResult,
    UserMemoryItem,
    format_memory_display,
    validate_and_normalize_memory_payload,
)

PREFERENCES_CATEGORY = "preferences"


def user_memory_namespace(tenant_id: str, user_id: str) -> tuple[str, str, str]:
    """构造严格按租户与个人隔离的 LangGraph Store 三级命名空间。"""
    t_id = (tenant_id or "").strip()
    u_id = (user_id or "").strip()
    if not t_id or not u_id:
        raise InvalidNamespaceError("长期记忆 Namespace 必须包含非空的 tenant_id 与 user_id")
    return (t_id, u_id, PREFERENCES_CATEGORY)


def parse_preference_namespace(namespace: tuple[str, ...]) -> tuple[str, str]:
    """校验并拆解三级偏好 Namespace `(tenant_id, user_id, 'preferences')`，防止跨租户或跨用户越界访问。"""
    if (
        not isinstance(namespace, tuple)
        or len(namespace) != 3
        or not namespace[0]
        or not namespace[1]
        or namespace[2] != PREFERENCES_CATEGORY
    ):
        raise InvalidNamespaceError(
            "非法长期记忆 Namespace：必须严格为 (tenant_id, user_id, 'preferences')"
        )
    return str(namespace[0]), str(namespace[1])


def _ensure_utc(dt: datetime) -> datetime:
    return dt.replace(tzinfo=timezone.utc) if dt.tzinfo is None else dt


def to_memory_item_schema(row: UserMemory) -> UserMemoryItem:
    """将 `UserMemory` ORM 实体转换为带中文可读摘要的 `UserMemoryItem` 响应模型。"""
    return UserMemoryItem(
        id=row.id,
        memory_type=row.memory_type,  # type: ignore[arg-type]
        memory_type_label=MEMORY_TYPE_LABELS.get(row.memory_type, row.memory_type),
        memory_key=row.memory_key,  # type: ignore[arg-type]
        memory_value=dict(row.memory_value or {}),
        display_text=format_memory_display(row.memory_key, row.memory_value or {}),
        source=row.source,  # type: ignore[arg-type]
        source_label=MEMORY_SOURCE_LABELS.get(row.source, row.source),
        source_conversation_id=row.source_conversation_id,
        version=row.version,
        created_at=_ensure_utc(row.created_at),
        updated_at=_ensure_utc(row.updated_at),
    )


def _row_to_store_value(row: UserMemory) -> dict[str, Any]:
    """构造存入 LangGraph `Item.value` 的完整结构化载荷。"""
    return {
        "id": row.id,
        "memory_type": row.memory_type,
        "memory_key": row.memory_key,
        "memory_value": dict(row.memory_value or {}),
        "display_text": format_memory_display(row.memory_key, row.memory_value or {}),
        "source": row.source,
        "source_conversation_id": row.source_conversation_id,
        "version": row.version,
    }


def is_user_memory_enabled(
    session: Session,
    current_user: User,
    settings: Settings | None = None,
) -> bool:
    """判断当前登录用户的长期记忆功能是否处于开启状态（全局开关 AND 个人开关）。"""
    if settings is not None and not settings.memory_enabled:
        return False
    row = session.scalars(
        select(UserMemorySetting).where(
            UserMemorySetting.tenant_id == current_user.tenant_id,
            UserMemorySetting.user_id == current_user.id,
        )
    ).one_or_none()
    return True if row is None else bool(row.memory_enabled)


def set_user_memory_enabled(
    session: Session,
    current_user: User,
    enabled: bool,
) -> MemorySettingResult:
    """开启或关闭当前登录用户的长期记忆功能（关闭时完整保留已存记忆，不执行删除）。"""
    now = datetime.now(timezone.utc)
    row = session.scalars(
        select(UserMemorySetting).where(
            UserMemorySetting.tenant_id == current_user.tenant_id,
            UserMemorySetting.user_id == current_user.id,
        )
    ).one_or_none()
    if row is None:
        row = UserMemorySetting(
            id=uuid4().hex,
            tenant_id=current_user.tenant_id,
            user_id=current_user.id,
            memory_enabled=bool(enabled),
            updated_at=now,
        )
        try:
            session.add(row)
            session.commit()
        except IntegrityError:
            session.rollback()
            row = session.scalars(
                select(UserMemorySetting).where(
                    UserMemorySetting.tenant_id == current_user.tenant_id,
                    UserMemorySetting.user_id == current_user.id,
                )
            ).one()
            row.memory_enabled = bool(enabled)
            row.updated_at = now
            session.commit()
    else:
        row.memory_enabled = bool(enabled)
        row.updated_at = now
        session.commit()
    return MemorySettingResult(memory_enabled=bool(row.memory_enabled), updated_at=row.updated_at)


def list_user_memories(
    session: Session,
    current_user: User,
    memory_type: str | None = None,
    limit: int = 50,
) -> list[UserMemoryItem]:
    """查询严格归属当前登录用户本人（`tenant_id + user_id`）的长期记忆列表，按最近更新时间倒序。"""
    query = select(UserMemory).where(
        UserMemory.tenant_id == current_user.tenant_id,
        UserMemory.user_id == current_user.id,
    )
    if memory_type:
        query = query.where(UserMemory.memory_type == memory_type)
    rows = session.scalars(
        query.order_by(UserMemory.updated_at.desc(), UserMemory.id).limit(max(1, limit))
    ).all()
    return [to_memory_item_schema(row) for row in rows]


def _upsert_memory_by_identity(
    session: Session,
    *,
    tenant_id: str,
    user_id: str,
    memory_key: str,
    memory_value: dict[str, Any],
    memory_type: str | None = None,
    source: str = "manual",
    source_conversation_id: str | None = None,
) -> tuple[UserMemory, bool]:
    """按 `(tenant_id, user_id, memory_key)` 幂等创建或乐观锁递增更新单条长期记忆。

    返回值：`(orm_row, changed)`
    - 若已存在相同 `memory_key` 且 `memory_value` 完全一致：幂等短路，不产生重复行、不无故自增 `version`，返回 `(existing, False)`；
    - 若已存在但 `memory_value` 发生变化：通过 `version == existing.version` 原子 CAS 更新并 `version + 1`；
    - 若并发插入触发数据库联合唯一索引 `IntegrityError`：自动回滚后重试读取并走更新/幂等分支。
    """
    norm_type, norm_key, norm_val = validate_and_normalize_memory_payload(
        memory_key, memory_value, memory_type
    )
    if source not in {"user_message", "manual"}:
        raise ValueError(f"非法的记忆来源: {source}")

    for _attempt in range(3):
        existing = session.scalars(
            select(UserMemory).where(
                UserMemory.tenant_id == tenant_id,
                UserMemory.user_id == user_id,
                UserMemory.memory_key == norm_key,
            )
        ).one_or_none()
        now = datetime.now(timezone.utc)

        if existing is not None:
            # 幂等检测：偏好内容完全未变时直接复用现有记录，避免图节点重入或重复指令导致版本号膨胀
            if dict(existing.memory_value or {}) == norm_val:
                return existing, False
            expected_ver = existing.version
            updated_rows = session.execute(
                update(UserMemory)
                .where(
                    UserMemory.id == existing.id,
                    UserMemory.tenant_id == tenant_id,
                    UserMemory.user_id == user_id,
                    UserMemory.version == expected_ver,
                )
                .values(
                    memory_type=norm_type,
                    memory_value=norm_val,
                    source=source,
                    source_conversation_id=(
                        source_conversation_id
                        if source_conversation_id is not None
                        else existing.source_conversation_id
                    ),
                    version=expected_ver + 1,
                    updated_at=now,
                )
                .execution_options(synchronize_session=False)
            ).rowcount
            if updated_rows == 1:
                session.commit()
                session.expire_all()
                refreshed = session.get(UserMemory, existing.id)
                assert refreshed is not None
                return refreshed, True
            session.rollback()
            continue

        new_row = UserMemory(
            id=uuid4().hex,
            tenant_id=tenant_id,
            user_id=user_id,
            memory_type=norm_type,
            memory_key=norm_key,
            memory_value=norm_val,
            source=source,
            source_conversation_id=source_conversation_id,
            version=1,
            created_at=now,
            updated_at=now,
        )
        try:
            session.add(new_row)
            session.commit()
            return new_row, True
        except IntegrityError:
            session.rollback()
            continue

    raise HTTPException(status_code=409, detail="长期记忆并发更新冲突，请稍后重试")


def upsert_user_memory(
    session: Session,
    current_user: User,
    memory_key: str,
    memory_value: dict[str, Any],
    *,
    memory_type: str | None = None,
    source: str = "manual",
    source_conversation_id: str | None = None,
) -> tuple[UserMemoryItem, bool]:
    """面向当前登录用户的幂等保存/更新长期记忆接口。"""
    row, changed = _upsert_memory_by_identity(
        session,
        tenant_id=current_user.tenant_id,
        user_id=current_user.id,
        memory_key=memory_key,
        memory_value=memory_value,
        memory_type=memory_type,
        source=source,
        source_conversation_id=source_conversation_id,
    )
    return to_memory_item_schema(row), changed


def update_user_memory_by_id(
    session: Session,
    current_user: User,
    memory_id: str,
    memory_value: dict[str, Any],
    expected_version: int,
    *,
    source: str = "manual",
) -> UserMemoryItem:
    """按主键 ID 编辑当前登录用户的单条记忆，强制执行归属校验与 `version` 乐观锁并发冲突检测。"""
    row = session.scalars(
        select(UserMemory).where(
            UserMemory.id == memory_id,
            UserMemory.tenant_id == current_user.tenant_id,
            UserMemory.user_id == current_user.id,
        )
    ).one_or_none()
    # 不存在与跨用户/跨租户访问统一返回 404，防止枚举探测他人记忆 ID
    if row is None:
        raise HTTPException(status_code=404, detail="长期记忆不存在或无权访问")

    norm_type, _norm_key, norm_val = validate_and_normalize_memory_payload(
        row.memory_key, memory_value, row.memory_type
    )
    now = datetime.now(timezone.utc)
    updated_count = session.execute(
        update(UserMemory)
        .where(
            UserMemory.id == row.id,
            UserMemory.tenant_id == current_user.tenant_id,
            UserMemory.user_id == current_user.id,
            UserMemory.version == expected_version,
        )
        .values(
            memory_type=norm_type,
            memory_value=norm_val,
            source=source,
            version=expected_version + 1,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    ).rowcount

    if updated_count != 1:
        session.rollback()
        raise HTTPException(status_code=409, detail="该条记忆已被其他窗口修改，请刷新后重试")

    session.commit()
    session.refresh(row)
    return to_memory_item_schema(row)


def delete_user_memory_by_id(
    session: Session,
    current_user: User,
    memory_id: str,
) -> None:
    """按主键 ID 删除当前登录用户的单条长期记忆；不存在或属于他人时统一抛 404。"""
    deleted = session.execute(
        delete(UserMemory).where(
            UserMemory.id == memory_id,
            UserMemory.tenant_id == current_user.tenant_id,
            UserMemory.user_id == current_user.id,
        )
    ).rowcount
    if deleted != 1:
        session.rollback()
        raise HTTPException(status_code=404, detail="长期记忆不存在或无权访问")
    session.commit()


def delete_user_memory_by_key(
    session: Session,
    current_user: User,
    memory_key: str,
) -> bool:
    """按业务键删除当前登录用户的某项长期偏好，返回是否真实删除了记录。"""
    deleted = session.execute(
        delete(UserMemory).where(
            UserMemory.tenant_id == current_user.tenant_id,
            UserMemory.user_id == current_user.id,
            UserMemory.memory_key == memory_key,
        )
    ).rowcount
    session.commit()
    return bool(deleted)


def clear_user_memories(session: Session, current_user: User) -> int:
    """清空当前登录用户本人的全部长期记忆，不影响聊天历史与其他账号记忆。"""
    deleted = session.execute(
        delete(UserMemory).where(
            UserMemory.tenant_id == current_user.tenant_id,
            UserMemory.user_id == current_user.id,
        )
    ).rowcount
    session.commit()
    return int(deleted or 0)


def format_memories_for_prompt(
    memories: list[dict[str, Any]] | list[UserMemoryItem],
    max_items: int = 10,
) -> str:
    """将当前用户已生效的长期记忆组装为安全、受优先级约束的系统上下文提示块。"""
    if not memories or max_items <= 0:
        return ""
    lines: list[str] = []
    for raw in memories[:max_items]:
        if isinstance(raw, UserMemoryItem):
            t_label = raw.memory_type_label
            k_name = raw.memory_key
            desc = raw.display_text
        else:
            m_type = str(raw.get("memory_type") or "")
            k_name = str(raw.get("memory_key") or "")
            m_val = raw.get("memory_value") if isinstance(raw.get("memory_value"), dict) else {}
            t_label = MEMORY_TYPE_LABELS.get(m_type, m_type)
            desc = str(raw.get("display_text") or format_memory_display(k_name, m_val))
        lines.append(f"- [{t_label} | {k_name}] {desc}")

    if not lines:
        return ""
    return (
        "【当前生效的用户个人长期记忆偏好】\n"
        "优先级与安全规则：\n"
        "1. 以下仅是该登录用户过往保存的默认习惯。若用户【本轮提问】提出了明确条件（例如“这次查全部订单”“查已发货订单”“详细解释”），必须无条件以本轮明确指令为准，不得被历史偏好绑架，也不得因临时指令擅自改写原偏好。\n"
        "2. 仅以下列出的偏好当前有效；历史对话或历史摘要中若出现未在此列出的旧习惯，均视为用户已删除/已遗忘，严禁再生效。\n"
        "3. 长期记忆绝不改变系统权限、用户角色与租户数据边界。\n"
        + "\n".join(lines)
    )


class SQLAlchemyMemoryStore(BaseStore):
    """基于 SQLAlchemy `agent_user_memories` 业务表实现的 LangGraph 官方 `BaseStore` 持久化适配器。

    支持通过 `StateGraph.compile(checkpointer=..., store=memory_store)` 直接挂载到 LangGraph，
    并在图节点中通过 `store.asearch(namespace)` / `store.aput(namespace, key, value)` / `store.adelete(namespace, key)`
    进行标准异步读写。
    """

    def __init__(self, session_factory: sessionmaker[Session]) -> None:
        self._session_factory = session_factory

    def batch(self, ops: Iterable[Op]) -> list[Result]:
        """同步批量执行 LangGraph Store 操作（GetOp / PutOp / SearchOp / ListNamespacesOp）。"""
        results: list[Result] = []
        with self._session_factory() as session:
            for op in ops:
                if isinstance(op, GetOp):
                    results.append(self._handle_get(session, op))
                elif isinstance(op, PutOp):
                    self._handle_put(session, op)
                    results.append(None)
                elif isinstance(op, SearchOp):
                    results.append(self._handle_search(session, op))
                elif isinstance(op, ListNamespacesOp):
                    results.append(self._handle_list_namespaces(session, op))
                else:
                    raise TypeError(f"不支持的 Store 操作类型: {type(op)!r}")
        return results

    async def abatch(self, ops: Iterable[Op]) -> list[Result]:
        """在线程池中异步执行批量 Store 操作，避免同步 SQLite I/O 阻塞 FastAPI 事件循环。"""
        op_list = list(ops)
        return await run_in_threadpool(self.batch, op_list)

    def _handle_get(self, session: Session, op: GetOp) -> Item | None:
        tenant_id, user_id = parse_preference_namespace(op.namespace)
        row = session.scalars(
            select(UserMemory).where(
                UserMemory.tenant_id == tenant_id,
                UserMemory.user_id == user_id,
                UserMemory.memory_key == op.key,
            )
        ).one_or_none()
        if row is None:
            return None
        return Item(
            value=_row_to_store_value(row),
            key=row.memory_key,
            namespace=op.namespace,
            created_at=_ensure_utc(row.created_at),
            updated_at=_ensure_utc(row.updated_at),
        )

    def _handle_put(self, session: Session, op: PutOp) -> None:
        tenant_id, user_id = parse_preference_namespace(op.namespace)
        # LangGraph Store 规范：PutOp.value 为 None 时表示删除该 key
        if op.value is None:
            session.execute(
                delete(UserMemory).where(
                    UserMemory.tenant_id == tenant_id,
                    UserMemory.user_id == user_id,
                    UserMemory.memory_key == op.key,
                )
            )
            session.commit()
            return

        payload = dict(op.value)
        inner_val = (
            dict(payload["memory_value"])
            if isinstance(payload.get("memory_value"), dict)
            else payload
        )
        m_type = payload.get("memory_type") if isinstance(payload.get("memory_type"), str) else None
        source = str(payload.get("source") or "user_message")
        if source not in {"user_message", "manual"}:
            source = "user_message"
        conv_id = (
            str(payload["source_conversation_id"])
            if payload.get("source_conversation_id")
            else None
        )
        _upsert_memory_by_identity(
            session,
            tenant_id=tenant_id,
            user_id=user_id,
            memory_key=op.key,
            memory_value=inner_val,
            memory_type=m_type,
            source=source,
            source_conversation_id=conv_id,
        )

    def _handle_search(self, session: Session, op: SearchOp) -> list[SearchItem]:
        # 强制校验完整的三级个人隔离前缀，绝不允许只传 ("shop_01",) 跨用户扫全店记忆！
        tenant_id, user_id = parse_preference_namespace(op.namespace_prefix)
        stmt = select(UserMemory).where(
            UserMemory.tenant_id == tenant_id,
            UserMemory.user_id == user_id,
        )
        if op.filter and isinstance(op.filter.get("memory_type"), str):
            stmt = stmt.where(UserMemory.memory_type == op.filter["memory_type"])

        rows = session.scalars(
            stmt.order_by(UserMemory.updated_at.desc(), UserMemory.id)
        ).all()

        items: list[SearchItem] = []
        q_lower = op.query.strip().casefold() if op.query else ""
        for row in rows:
            val_dict = _row_to_store_value(row)
            if q_lower:
                searchable = f"{row.memory_key} {row.memory_type} {val_dict['display_text']}".casefold()
                if q_lower not in searchable:
                    continue
            items.append(
                SearchItem(
                    namespace=(tenant_id, user_id, PREFERENCES_CATEGORY),
                    key=row.memory_key,
                    value=val_dict,
                    created_at=_ensure_utc(row.created_at),
                    updated_at=_ensure_utc(row.updated_at),
                    score=1.0 if q_lower else None,
                )
            )
        start = max(0, op.offset)
        end = start + max(0, op.limit)
        return items[start:end]

    def _handle_list_namespaces(
        self, session: Session, op: ListNamespacesOp
    ) -> list[tuple[str, ...]]:
        rows = session.execute(
            select(UserMemory.tenant_id, UserMemory.user_id).distinct()
        ).all()
        namespaces: list[tuple[str, ...]] = [
            (str(t_id), str(u_id), PREFERENCES_CATEGORY) for t_id, u_id in rows
        ]
        if op.match_conditions:
            filtered: list[tuple[str, ...]] = []
            for ns in namespaces:
                matched = True
                for cond in op.match_conditions:
                    path = tuple(str(p) for p in cond.path if p != "*")
                    if cond.match_type == "prefix" and ns[: len(path)] != path:
                        matched = False
                        break
                    if cond.match_type == "suffix" and ns[-len(path) :] != path:
                        matched = False
                        break
                if matched:
                    filtered.append(ns)
            namespaces = filtered
        if op.max_depth is not None:
            namespaces = sorted({ns[: op.max_depth] for ns in namespaces})
        start = max(0, op.offset)
        end = start + max(0, op.limit)
        return namespaces[start:end]
