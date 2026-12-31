"""对话会话与消息生命周期服务：服务端维护对话历史；一轮完成后才作为下一轮的模型上下文。

【模块作用】
- 管理 `Conversation`（会话主表）与 `ConversationMessage`（消息明细表）的完整状态流转：
  `begin_turn`（校验归属 + 抢并发锁 + 加载历史 + 写入本轮 user）
  -> `append_message`（流式过程中追加工具调用/工具结果）
  -> `complete_turn`（写入最终回答 + 批量置 complete + 释放锁）
  或 `fail_turn`（回滚脏事务 + 保留半截文本 + 置 failed/interrupted + 释放锁）。

【核心机制对比（类似方法 / 替代方案）】
1. 历史上下文存储方式：
   - 替代方案 A（无状态客户端传 history）：前端每次请求把全部聊天记录打包发给后端，后端省去查库，
     但前端可以篡改历史 assistant/tool 内容诱导模型越权，且换设备/刷新页面后容易丢失上下文。
   - 替代方案 B（Redis / LangChain Memory 内存缓存）：读写更快，但重启易丢或需要额外维护 Redis 与数据库的双写一致性。
   - 本项目方案（SQLite 服务端持久化）：以数据库为单一事实来源（Single Source of Truth），
     零外部中间件依赖，天然支持多端历史回放、完整工具调用审计和异常断点留痕。
2. 同一会话防并发写入机制：
   - 替代方案 A（数据库悲观锁 `SELECT ... FOR UPDATE`）：SQLite 不支持行级锁，长时间持有锁会直接阻塞整库其他请求。
   - 替代方案 B（Redis `SET NX EX` 分布式锁）：适合多机高并发部署，但需要引入 Redis 基础设施。
   - 本项目方案（数据库行级租约字段 `active_request_id` + 10 分钟超时抢占 CAS 更新）：
     在纯 SQLite 单机/轻量场景下，用一条原子条件 `UPDATE` 即可实现防连点冲突（409）且自带防崩溃死锁自愈能力。
"""

import asyncio
import json
import logging
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from typing import Literal
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..models.conversation import Conversation, ConversationMessage, ConversationTicketDraft
from ..models.memory import ConversationPausedTurn
from ..models.ticket import Ticket
from ..models.user import User
from ..schemas.agent import (
    AgentContinueInput,
    AgentControlResult,
    AgentInput,
    AgentPauseControlInput,
    AgentResult,
    AgentResumeInput,
    PausedTurnView,
    PendingTicketDraft,
    agentticketsInput,
    agentticketsResult,
)
from .agent import find_owned_order
from .agent_trace import report_control_diagnostic
from .run_control import get_owned_run_controller
from .tickets import create_ticket

logger = logging.getLogger(__name__)
STALE_LEASE = timedelta(minutes=10)


@dataclass
class ChatTurn:
    """描述一次用户提问或断点恢复的完整生命周期上下文（仅在单次请求内存中流转）。

    - `request_id`：始终指向原始业务轮次 ID，用于关联 `agent_messages` 中的同一轮消息。
    - `lock_id`：对应 `Conversation.active_request_id` 的本次执行锁凭证；普通提问与 `request_id` 相同，
      断点恢复和异常补偿每次生成独立的 `lock_id`，防止旧请求晚到误释放新持有者的锁。
    """

    conversation_id: str
    title: str
    request_id: str
    messages: list[dict]
    finished: bool = False
    lock_id: str = ""
    draft_id: str | None = None
    action: Literal["confirm", "cancel"] | None = None
    question: str | None = None
    missing_checkpoint_cancel: bool = False
    history_records: list[ConversationMessage] = field(default_factory=list)
    pause_version: int = 1
    is_continuing: bool = False
    prior_partial_text: str = ""

    def __post_init__(self) -> None:
        if not self.lock_id:
            self.lock_id = self.request_id


def owned_conversation(session: Session, user: User, conversation_id: str) -> Conversation:
    """按会话 ID、当前用户 ID 与租户 ID 三重条件校验并返回归属会话。

    【作用是什么】
    - 统一的数据归属守门员（Ownership Guard），供历史详情查询和续聊 `begin_turn` 共用。

    【安全设计说明】
    - 故意把“会话不存在”和“会话属于他人/其他租户”统一抛出 `404` 而不是区分 404/403，
      避免攻击者通过状态码差异枚举探测出其他用户存在的 `conversation_id`。
    """
    row = session.scalars(
        select(Conversation).where(
            Conversation.id == conversation_id,
            Conversation.user_id == user.id,
            Conversation.tenant_id == user.tenant_id,
        )
    ).one_or_none()
    if row is None:
        raise HTTPException(404, "对话不存在或无权访问")
    return row


def saved_messages(session: Session, conversation_id: str) -> list[ConversationMessage]:
    """按写入先后顺序读取某会话下已落库的全部消息记录。

    【为什么按自增主键 `id` 排序而不是按 `created_at` 排序】
    - 同一轮对话里，新建会话时会连续批量写入 `system`、历史消息与 `user` 消息，它们的 `created_at` 往往完全相同；
      自增整型主键 `ConversationMessage.id` 单调严格递增，能 100% 保证消息顺序不发生抖动或颠倒。
    """
    return list(
        session.scalars(
            select(ConversationMessage)
            .where(ConversationMessage.conversation_id == conversation_id)
            .order_by(ConversationMessage.id)
        ).all()
    )


def append_message(
    session: Session,
    turn: ChatTurn,
    raw: dict,
    message: str | None = None,
    commit: bool = True,
) -> None:
    """向当前轮次追加一条 `pending` 状态的对话过程消息（如工具调用指令、工具返回结果或最终回答）。

    【作用是什么】
    - 将 OpenAI 原始消息字典存入 `content`（JSON 列，供后续还原模型上下文），
      同时将面向人类展示的纯文本存入 `message` 列，做到“模型协议格式”与“前端展示文本”解耦存储。

    【为什么提供 `commit: bool = True` 参数】
    - 工具调用中间步骤传 `commit=True`：每完成一步工具执行就立即落库，即使后续大模型超时崩溃也能留痕排查；
    - 终态收尾 `complete_turn` 中传 `commit=False`：把最终 assistant 写入与批量改 `complete`、释放锁合并到同一事务中原子提交。
    """
    session.add(
        ConversationMessage(
            conversation_id=turn.conversation_id,
            request_id=turn.request_id,
            role=raw["role"],
            message=message if message is not None else (raw.get("content") or ""),
            content=raw,
            status="pending",
            created_at=datetime.now(timezone.utc),
        )
    )
    if commit:
        session.commit()


def _format_assistant_json(route: str, order_id: str | None, message: str) -> str:
    """将助手最终回答封装为约定的结构化 JSON 字符串（`ensure_ascii=False` 保留直观中文，减少无效转义 Token）。"""
    return json.dumps(
        {"route": route, "order_id": order_id, "message": message},
        ensure_ascii=False,
    )


def _to_model_message(item: ConversationMessage) -> dict:
    """将数据库记录还原为发给大模型的消息；assistant 统一为标准 JSON 格式。

    【作用是什么】
    - 把落库的 `ConversationMessage` 转换为 OpenAI Chat Completions 合法的消息字典。
    - 对“最终文本回复类 assistant”重新封装为标准 JSON 字符串；对 `user`、`tool` 和带 `tool_calls` 的 `assistant`
      仅白名单提取 OpenAI 协议字段（`role/content/tool_calls/tool_call_id`），剔除内部元数据（如 `answer`/`error`）。

    【为什么要把历史 assistant 还原成 JSON 而不是直接发纯文本】
    - 大模型会强烈模仿上下文里历史 assistant 的输出风格（Few-shot 效应）。
    - 如果发给模型的历史全是纯文本，模型在后续轮次很容易忘记输出 JSON 对象，导致流式解析器报格式错误；
      而前端展示依然读 item.message（纯文本），互不冲突。
    """
    if item.role == "assistant" and not item.content.get("tool_calls"):
        answer = item.content.get("answer")
        route = answer.get("route", "answer") if isinstance(answer, dict) else "answer"
        order_id = answer.get("order_id") if isinstance(answer, dict) else None
        text = item.message or (item.content.get("content") or "")
        return {"role": "assistant", "content": _format_assistant_json(route, order_id, text)}
    return {
        key: value
        for key, value in item.content.items()
        if key in {"role", "content", "tool_calls", "tool_call_id"}
    }


def _normalize_client_history(history: list[dict]) -> list[dict]:
    """首次建会话时兼容客户端传入的 history，将纯文本 assistant 同样统一为 JSON。

    【作用是什么】
    - 当老版客户端或新开页面带着未入库的纯文本 `history` 首次发起对话时，
      补齐与 `_to_model_message` 一致的 JSON 风格，避免首轮历史破坏大模型的结构化输出稳定性。
    """
    normalized: list[dict] = []
    for item in history:
        if item.get("role") == "assistant":
            text = (item.get("content") or "").strip()
            if not text.startswith("{"):
                normalized.append(
                    {"role": "assistant", "content": _format_assistant_json("answer", None, text)}
                )
                continue
        normalized.append(item)
    return normalized


def public_draft_dict(draft: dict | ConversationTicketDraft) -> dict:
    """提取仅面向前端展示的安全草稿字典（绝不暴露内部锁、request_id 与幂等键）。"""
    if isinstance(draft, ConversationTicketDraft):
        return {
            "draft_id": draft.draft_id,
            "order_id": draft.order_id,
            "order_no": draft.order_no,
            "question": draft.question,
        }
    return {
        "draft_id": str(draft["draft_id"]),
        "order_id": str(draft["order_id"]),
        "order_no": str(draft["order_no"]),
        "question": str(draft["question"]),
    }


async def _inspect_checkpoint(
    checkpointer, conversation_id: str
) -> tuple[bool, dict | None, dict | None]:
    """读取指定会话线程的检查点快照，返回 `(检查点库是否异常不可用, channel_values, interrupt载荷)`。"""
    if checkpointer is None:
        return False, None, None
    try:
        tup = await checkpointer.aget_tuple({"configurable": {"thread_id": conversation_id}})
    except Exception:
        logger.exception("读取检查点失败 conversation_id=%s", conversation_id)
        return True, None, None
    if tup is None:
        return False, None, None
    values = dict(tup.checkpoint.get("channel_values") or {})
    interrupt_payload: dict | None = None
    for _task_id, channel, write_val in tup.pending_writes or []:
        if channel == "__interrupt__" and write_val:
            first = write_val[0] if isinstance(write_val, (list, tuple)) else write_val
            raw_val = getattr(first, "value", first)
            if isinstance(raw_val, dict):
                interrupt_payload = dict(raw_val)
                break
    return False, values, interrupt_payload


def _write_turn_messages_deduped(
    session: Session,
    conversation_id: str,
    request_id: str,
    result: AgentResult,
    tool_messages: list[dict] | None = None,
) -> None:
    """按原始 request_id 去重写入工具观察结果与唯一最终回答，并将本轮 pending 消息批量转为 complete。"""
    existing = list(
        session.scalars(
            select(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == conversation_id,
                ConversationMessage.request_id == request_id,
            )
            .order_by(ConversationMessage.id)
        ).all()
    )
    existing_tool_ids = {
        item.content.get("tool_call_id")
        for item in existing
        if item.role == "tool" and isinstance(item.content, dict)
    }
    now = datetime.now(timezone.utc)
    for tmsg in tool_messages or []:
        tcid = tmsg.get("tool_call_id")
        if tcid and tcid in existing_tool_ids:
            continue
        session.add(
            ConversationMessage(
                conversation_id=conversation_id,
                request_id=request_id,
                role="tool",
                message=tmsg.get("content") or "",
                content=tmsg,
                status="complete",
                created_at=now,
            )
        )
        if tcid:
            existing_tool_ids.add(tcid)

    has_final_assistant = any(
        item.role == "assistant"
        and isinstance(item.content, dict)
        and not item.content.get("tool_calls")
        and not item.content.get("error")
        for item in existing
    )
    if not has_final_assistant:
        raw_assistant: dict = {
            "role": "assistant",
            "content": result.message,
            "answer": {"route": result.route, "order_id": result.order_id},
        }
        if result.ticket is not None:
            raw_assistant["ticket"] = result.ticket.model_dump(mode="json")
        session.add(
            ConversationMessage(
                conversation_id=conversation_id,
                request_id=request_id,
                role="assistant",
                message=result.message,
                content=raw_assistant,
                status="complete",
                created_at=now,
            )
        )

    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.conversation_id == conversation_id,
            ConversationMessage.request_id == request_id,
            ConversationMessage.status == "pending",
        )
        .values(status="complete")
    )


def begin_turn(session: Session, user: User, payload: AgentInput, prompt: str) -> ChatTurn:
    """开启一轮新对话：校验归属、检查无挂起售后草稿、CAS 抢占并发锁并落库本轮 user 消息。"""
    now = datetime.now(timezone.utc)
    request_id = uuid4().hex
    if payload.conversation_id:
        row = owned_conversation(session, user, payload.conversation_id)
        if row.pending_draft is not None:
            raise HTTPException(409, "当前对话有待确认的售后申请，请先确认或取消后再继续提问")
        unfinished_draft = session.scalars(
            select(ConversationTicketDraft).where(
                ConversationTicketDraft.conversation_id == row.id,
                ConversationTicketDraft.status.in_(("PENDING", "CONFIRMING", "CANCELLING")),
            )
        ).first()
        if unfinished_draft is not None:
            raise HTTPException(409, "当前对话有未完成的售后申请，请先确认或取消后再继续提问")

        unfinished_pause = session.scalars(
            select(ConversationPausedTurn).where(
                ConversationPausedTurn.conversation_id == row.id,
                ConversationPausedTurn.status.in_(("PAUSING", "PAUSED", "CONTINUING")),
            )
        ).first()
        if unfinished_pause is not None:
            raise HTTPException(
                409, "当前对话有已暂停的回答，请先点击继续回答或停止回答后再发送新问题"
            )

        stale_before = now - STALE_LEASE
        acquired = session.execute(
            update(Conversation)
            .where(
                Conversation.id == row.id,
                Conversation.user_id == user.id,
                Conversation.tenant_id == user.tenant_id,
                Conversation.pending_draft.is_(None),
                or_(
                    Conversation.active_request_id.is_(None),
                    Conversation.updated_at < stale_before,
                ),
            )
            .values(active_request_id=request_id, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if acquired != 1:
            session.rollback()
            raise HTTPException(409, "此对话正在回答中，请稍后再发送")

        session.execute(
            update(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == row.id,
                ConversationMessage.status == "pending",
            )
            .values(status="interrupted")
        )
        complete_rows = [
            item
            for item in saved_messages(session, row.id)
            if item.status == "complete" and item.role != "system"
        ]
        previous = [_to_model_message(item) for item in complete_rows]
    else:
        complete_rows = []
        row = Conversation(
            id=uuid4().hex,
            user_id=user.id,
            tenant_id=user.tenant_id,
            title=" ".join(payload.message.split())[:50],
            created_at=now,
            updated_at=now,
            active_request_id=request_id,
            pending_draft=None,
        )
        session.add(row)
        session.flush()
        previous = _normalize_client_history([item.model_dump() for item in payload.history])

    turn = ChatTurn(
        row.id,
        row.title,
        request_id,
        [
            {"role": "system", "content": prompt},
            *previous,
            {"role": "user", "content": payload.message},
        ],
        lock_id=request_id,
        question=payload.message,
        history_records=complete_rows,
    )
    if not payload.conversation_id:
        for raw in turn.messages[:-1]:
            session.add(
                ConversationMessage(
                    conversation_id=row.id,
                    request_id=request_id,
                    role=raw["role"],
                    message=raw.get("content") or "",
                    content=raw,
                    status="complete",
                    created_at=now,
                )
            )
    session.add(
        ConversationMessage(
            conversation_id=row.id,
            request_id=request_id,
            role="user",
            message=payload.message,
            content={"role": "user", "content": payload.message},
            status="pending",
            created_at=now,
        )
    )
    session.commit()
    return turn


def pause_turn(session: Session, user: User, turn: ChatTurn, draft: dict) -> dict:
    """当状态图在 `confirm_ticket` 节点触发 `interrupt()` 挂起后：同事务写入 PENDING 决策与会话草稿并释放流锁。"""
    now = datetime.now(timezone.utc)
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    conv_draft = {
        **public_draft_dict(draft),
        "request_id": turn.request_id,
    }
    updated = session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.user_id == user.id,
            Conversation.tenant_id == user.tenant_id,
            Conversation.active_request_id == lock_id,
        )
        .values(
            pending_draft=conv_draft,
            active_request_id=None,
            updated_at=now,
        )
        .execution_options(synchronize_session=False)
    ).rowcount
    if updated != 1:
        session.rollback()
        raise RuntimeError("会话锁已失效，无法保存待确认售后草稿")

    existing = session.get(ConversationTicketDraft, draft["draft_id"])
    if existing is None:
        session.add(
            ConversationTicketDraft(
                draft_id=draft["draft_id"],
                tenant_id=user.tenant_id,
                user_id=user.id,
                conversation_id=turn.conversation_id,
                request_id=turn.request_id,
                order_id=draft["order_id"],
                order_no=draft["order_no"],
                tool_call_id=draft["tool_call_id"],
                idempotency_key=draft["idempotency_key"],
                status="PENDING",
                question=draft["question"],
                ticket_id=None,
                created_at=now,
                updated_at=now,
            )
        )
    # 若该轮此前曾暂停并点击“继续回答”后走到了售后草稿确认阶段，结束普通回答暂停记录，交由售后草稿状态机接管
    session.execute(
        update(ConversationPausedTurn)
        .where(
            ConversationPausedTurn.conversation_id == turn.conversation_id,
            ConversationPausedTurn.request_id == turn.request_id,
            ConversationPausedTurn.status.in_(("PAUSING", "PAUSED", "CONTINUING")),
        )
        .values(status="COMPLETED", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    turn.finished = True
    return public_draft_dict(draft)


def _acquire_resume_tx(
    session: Session,
    user: User,
    payload: AgentResumeInput,
    cleaned_question: str | None,
    missing_checkpoint_cancel: bool,
) -> ChatTurn:
    """在单个数据库事务中校验草稿归属、本人订单权限，并通过双表 CAS 抢占恢复锁与决策状态。"""
    row = owned_conversation(session, user, payload.conversation_id)
    decision_row = session.get(ConversationTicketDraft, payload.draft_id)
    if (
        decision_row is None
        or decision_row.conversation_id != row.id
        or decision_row.user_id != user.id
        or decision_row.tenant_id != user.tenant_id
    ):
        raise HTTPException(409, "该售后草稿已失效或不存在，请刷新对话")

    if decision_row.status != "PENDING":
        raise HTTPException(409, "该售后草稿正在处理或已完成，请勿重复操作")

    if payload.action == "confirm":
        if find_owned_order(session, user, decision_row.order_id) is None:
            raise HTTPException(404, "订单不存在或无权访问")

    if missing_checkpoint_cancel:
        existing_ticket = session.scalars(
            select(Ticket).where(
                Ticket.tenant_id == user.tenant_id,
                Ticket.customer_id == user.id,
                Ticket.idempotency_key == decision_row.idempotency_key,
            )
        ).one_or_none()
        if existing_ticket is not None:
            raise HTTPException(409, "该售后申请已生成工单，请刷新查看结果")

    now = datetime.now(timezone.utc)
    stale_before = now - STALE_LEASE
    new_lock_id = uuid4().hex

    conv_updated = session.execute(
        update(Conversation)
        .where(
            Conversation.id == row.id,
            Conversation.user_id == user.id,
            Conversation.tenant_id == user.tenant_id,
            Conversation.pending_draft["draft_id"].as_string() == payload.draft_id,
            Conversation.pending_draft["request_id"].as_string() == decision_row.request_id,
            or_(
                Conversation.active_request_id.is_(None),
                Conversation.updated_at < stale_before,
            ),
        )
        .values(active_request_id=new_lock_id, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount

    next_status = "CONFIRMING" if payload.action == "confirm" else "CANCELLING"
    draft_updates: dict = {"status": next_status, "updated_at": now}
    if payload.action == "confirm" and cleaned_question is not None:
        draft_updates["question"] = cleaned_question

    draft_updated = session.execute(
        update(ConversationTicketDraft)
        .where(
            ConversationTicketDraft.draft_id == payload.draft_id,
            ConversationTicketDraft.user_id == user.id,
            ConversationTicketDraft.tenant_id == user.tenant_id,
            ConversationTicketDraft.conversation_id == row.id,
            ConversationTicketDraft.request_id == decision_row.request_id,
            ConversationTicketDraft.status == "PENDING",
        )
        .values(**draft_updates)
        .execution_options(synchronize_session=False)
    ).rowcount

    if conv_updated != 1 or draft_updated != 1:
        session.rollback()
        raise HTTPException(409, "该售后草稿正在处理或已处理，请刷新对话")

    session.commit()
    final_question = cleaned_question if payload.action == "confirm" else decision_row.question
    return ChatTurn(
        conversation_id=row.id,
        title=row.title,
        request_id=decision_row.request_id,
        messages=[],
        lock_id=new_lock_id,
        draft_id=payload.draft_id,
        action=payload.action,
        question=final_question,
        missing_checkpoint_cancel=missing_checkpoint_cancel,
    )


async def begin_resume_turn(
    session: Session,
    user: User,
    payload: AgentResumeInput,
    checkpointer,
) -> ChatTurn:
    """开启售后草稿确认/取消恢复轮次：先鉴权与核对检查点，再执行双表原子 CAS 冻结决策。"""
    row = await run_in_threadpool(owned_conversation, session, user, payload.conversation_id)
    cleaned_question = payload.question.strip() if payload.question is not None else None
    if payload.action == "confirm" and not cleaned_question:
        raise HTTPException(422, "确认提交售后申请时问题描述不能为空")

    decision_row = await run_in_threadpool(session.get, ConversationTicketDraft, payload.draft_id)
    if (
        decision_row is None
        or decision_row.conversation_id != row.id
        or decision_row.user_id != user.id
        or decision_row.tenant_id != user.tenant_id
    ):
        raise HTTPException(409, "该售后草稿已失效或不存在，请刷新对话")
    if decision_row.status != "PENDING":
        raise HTTPException(409, "该售后草稿正在处理或已完成，请勿重复操作")

    cp_unavailable, cp_values, cp_interrupt = await _inspect_checkpoint(checkpointer, row.id)
    has_matching_interrupt = (
        not cp_unavailable
        and cp_interrupt is not None
        and cp_interrupt.get("draft_id") == payload.draft_id
        and (cp_values or {}).get("request_id") == decision_row.request_id
    )
    is_genuinely_missing = not cp_unavailable and cp_values is None and cp_interrupt is None

    missing_checkpoint_cancel = False
    if not has_matching_interrupt:
        if is_genuinely_missing and payload.action == "cancel":
            missing_checkpoint_cancel = True
        else:
            raise HTTPException(409, "售后草稿断点缺失或状态不匹配，请刷新对话处理")

    return await run_in_threadpool(
        _acquire_resume_tx,
        session,
        user,
        payload,
        cleaned_question,
        missing_checkpoint_cancel,
    )


def complete_turn(
    session: Session,
    turn: ChatTurn,
    result: AgentResult,
    tool_messages: list[dict] | None = None,
) -> AgentResult:
    """本轮问答或断点恢复成功收尾：校验当前 lock_id，去重落库消息，更新决策终态并清空草稿与锁。"""
    now = datetime.now(timezone.utc)
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    draft_id = getattr(turn, "draft_id", None)

    conv_where = [
        Conversation.id == turn.conversation_id,
        Conversation.active_request_id == lock_id,
    ]
    if draft_id is not None:
        conv_where.append(Conversation.pending_draft["draft_id"].as_string() == draft_id)

    released = session.execute(
        update(Conversation)
        .where(*conv_where)
        .values(active_request_id=None, pending_draft=None, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if released != 1:
        session.rollback()
        raise RuntimeError("会话锁已变更，放弃过期的结果写入")

    if draft_id is not None:
        terminal_status = "CONFIRMED" if result.ticket is not None else "CANCELLED"
        session.execute(
            update(ConversationTicketDraft)
            .where(ConversationTicketDraft.draft_id == draft_id)
            .values(
                status=terminal_status,
                ticket_id=result.ticket.id if result.ticket is not None else None,
                updated_at=now,
            )
            .execution_options(synchronize_session=False)
        )

    _write_turn_messages_deduped(
        session,
        turn.conversation_id,
        turn.request_id,
        result,
        tool_messages=tool_messages,
    )
    session.execute(
        update(ConversationPausedTurn)
        .where(
            ConversationPausedTurn.conversation_id == turn.conversation_id,
            ConversationPausedTurn.request_id == turn.request_id,
            ConversationPausedTurn.status.in_(("PAUSING", "PAUSED", "CONTINUING")),
        )
        .values(status="COMPLETED", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    turn.finished = True
    return result.model_copy(
        update={"conversation_id": turn.conversation_id, "title": turn.title}
    )


def fail_turn(
    session: Session,
    turn: ChatTurn,
    text: str = "",
    reason: str = "回答未完成",
    status: str = "failed",
) -> None:
    """普通提问异常或中断时的收尾：仅在仍持有本人 lock_id 时释放锁并标记消息中断，绝不覆盖新持有者。"""
    if turn.finished:
        return
    session.rollback()
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    now = datetime.now(timezone.utc)
    released = session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == lock_id,
        )
        .values(active_request_id=None, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if released != 1:
        session.rollback()
        return

    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.conversation_id == turn.conversation_id,
            ConversationMessage.request_id == turn.request_id,
            ConversationMessage.status == "pending",
        )
        .values(status=status)
    )
    session.add(
        ConversationMessage(
            conversation_id=turn.conversation_id,
            request_id=turn.request_id,
            role="assistant",
            message=text,
            content={"role": "assistant", "content": text, "error": reason},
            status=status,
            created_at=now,
        )
    )
    # 若在尚未完成安全暂停持久化前客户端网络意外断开或异常失败，不能把悬空的 PAUSING 误留为已确认暂停
    session.execute(
        update(ConversationPausedTurn)
        .where(
            ConversationPausedTurn.conversation_id == turn.conversation_id,
            ConversationPausedTurn.request_id == turn.request_id,
            ConversationPausedTurn.status.in_(("PAUSING", "CONTINUING")),
        )
        .values(status="STOPPED", partial_text=text, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    turn.finished = True


def request_pause_turn(
    session: Session,
    user: User,
    payload: AgentPauseControlInput,
) -> AgentControlResult:
    """受理用户主动暂停控制请求：区分“已受理正在等待安全边界（pausing）”与“已落盘暂停（paused）”，绝不覆盖已完成终态或售后草稿。"""
    row = owned_conversation(session, user, payload.conversation_id)
    if row.pending_draft is not None:
        raise HTTPException(409, "当前对话正在等待售后申请确认，无法执行回答暂停")
    has_draft = session.scalars(
        select(ConversationTicketDraft).where(
            ConversationTicketDraft.conversation_id == row.id,
            ConversationTicketDraft.status.in_(("PENDING", "CONFIRMING", "CANCELLING")),
        )
    ).first()
    if has_draft is not None:
        raise HTTPException(409, "当前对话正在等待售后申请确认，无法执行回答暂停")

    paused_row = session.scalars(
        select(ConversationPausedTurn).where(
            ConversationPausedTurn.conversation_id == row.id,
            ConversationPausedTurn.request_id == payload.request_id,
        )
    ).one_or_none()

    if paused_row is not None:
        if paused_row.status == "PAUSED":
            return AgentControlResult(
                status="paused",
                conversation_id=row.id,
                request_id=payload.request_id,
                pause_version=paused_row.pause_version,
                partial_text=paused_row.partial_text,
            )
        if paused_row.status in {"COMPLETED", "STOPPED"}:
            raise HTTPException(409, "当前回答已结束，无法暂停")

    ctrl = get_owned_run_controller(
        tenant_id=user.tenant_id,
        user_id=user.id,
        conversation_id=row.id,
        request_id=payload.request_id,
    )
    if ctrl is None:
        # 检查该请求是否已经正常完成或中断结束（暂停请求晚于完成）
        msgs = list(
            session.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.conversation_id == row.id,
                    ConversationMessage.request_id == payload.request_id,
                )
            ).all()
        )
        if not msgs or all(m.status != "pending" for m in msgs):
            raise HTTPException(409, "当前回答已完成或已结束，无法暂停")
        raise HTTPException(409, "未找到活跃中的回答任务，请刷新查看最新状态")

    if ctrl.stop_requested:
        raise HTTPException(409, "当前回答正在停止中，无法转为暂停")

    now = datetime.now(timezone.utc)
    user_msg = session.scalars(
        select(ConversationMessage)
        .where(
            ConversationMessage.conversation_id == row.id,
            ConversationMessage.request_id == payload.request_id,
            ConversationMessage.role == "user",
        )
        .order_by(ConversationMessage.id)
    ).first()
    q_text = user_msg.message if user_msg is not None else ""

    try:
        if paused_row is None:
            paused_row = ConversationPausedTurn(
                id=uuid4().hex,
                tenant_id=user.tenant_id,
                user_id=user.id,
                conversation_id=row.id,
                request_id=payload.request_id,
                pause_version=1,
                status="PAUSING",
                question=q_text,
                partial_text="",
                completed_rounds=0,
                created_at=now,
                updated_at=now,
            )
            session.add(paused_row)
        elif paused_row.status == "CONTINUING":
            paused_row.status = "PAUSING"
            paused_row.updated_at = now
        session.commit()
    except IntegrityError:
        # 并发双点暂停竞态：另一控制请求或流本身已率先插入该轮记录，回滚后幂等读取最新真实状态
        session.rollback()
        paused_row = session.scalars(
            select(ConversationPausedTurn).where(
                ConversationPausedTurn.conversation_id == row.id,
                ConversationPausedTurn.request_id == payload.request_id,
            )
        ).one()
        if paused_row.status in {"COMPLETED", "STOPPED"}:
            raise HTTPException(409, "当前回答已结束，无法暂停")

    # 数据库 PAUSING 记录持久化完成后再置位内存信号唤醒流协程，避免与流落盘争抢首次 INSERT
    if not ctrl.request_pause():
        raise HTTPException(409, "当前回答正在停止中，无法转为暂停")

    ack_status: Literal["pausing", "paused"] = (
        "paused" if paused_row.status == "PAUSED" else "pausing"
    )
    return AgentControlResult(
        status=ack_status,
        conversation_id=row.id,
        request_id=payload.request_id,
        pause_version=paused_row.pause_version,
        partial_text=paused_row.partial_text,
    )


def pause_answer_turn(
    session: Session,
    user: User,
    turn: ChatTurn,
    partial_text: str,
    completed_rounds: int,
) -> PausedTurnView:
    """当状态图在安全边界进入 `pause_checkpoint` 并完成 Checkpointer 落盘后：持久化 PAUSED 状态并释放活跃流锁。"""
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    for attempt in range(2):
        now = datetime.now(timezone.utc)
        released = session.execute(
            update(Conversation)
            .where(
                Conversation.id == turn.conversation_id,
                Conversation.user_id == user.id,
                Conversation.tenant_id == user.tenant_id,
                Conversation.active_request_id == lock_id,
            )
            .values(active_request_id=None, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if released != 1:
            session.rollback()
            raise RuntimeError("会话锁已失效，无法保存回答暂停快照")

        paused_row = session.scalars(
            select(ConversationPausedTurn).where(
                ConversationPausedTurn.conversation_id == turn.conversation_id,
                ConversationPausedTurn.request_id == turn.request_id,
            )
        ).one_or_none()

        q_text = turn.question or ""
        if not q_text:
            u_msg = session.scalars(
                select(ConversationMessage)
                .where(
                    ConversationMessage.conversation_id == turn.conversation_id,
                    ConversationMessage.request_id == turn.request_id,
                    ConversationMessage.role == "user",
                )
                .order_by(ConversationMessage.id)
            ).first()
            q_text = u_msg.message if u_msg is not None else ""

        if paused_row is None:
            final_version = 1
            paused_row = ConversationPausedTurn(
                id=uuid4().hex,
                tenant_id=user.tenant_id,
                user_id=user.id,
                conversation_id=turn.conversation_id,
                request_id=turn.request_id,
                pause_version=final_version,
                status="PAUSED",
                question=q_text,
                partial_text=partial_text,
                completed_rounds=completed_rounds,
                created_at=now,
                updated_at=now,
            )
            session.add(paused_row)
        else:
            # 若是从 CONTINUING 恢复后再次暂停，递增 pause_version 防止旧恢复令牌重放
            final_version = (
                paused_row.pause_version + 1
                if turn.is_continuing
                else max(1, paused_row.pause_version)
            )
            paused_row.pause_version = final_version
            paused_row.status = "PAUSED"
            paused_row.partial_text = partial_text
            paused_row.completed_rounds = completed_rounds
            if q_text:
                paused_row.question = q_text
            paused_row.updated_at = now

        try:
            session.commit()
            break
        except IntegrityError:
            session.rollback()
            if attempt == 1:
                raise
    turn.finished = True
    return PausedTurnView(
        request_id=turn.request_id,
        pause_version=final_version,
        status="PAUSED",
        question=paused_row.question,
        partial_text=partial_text,
        can_continue=True,
        can_stop=True,
    )


def _acquire_continue_tx(
    session: Session,
    user: User,
    payload: AgentContinueInput,
) -> ChatTurn:
    """在单事务内通过双表 CAS 校验租户/用户/会话/原 request_id/pause_version/PAUSED 状态并抢占继续执行锁。"""
    row = owned_conversation(session, user, payload.conversation_id)
    if row.pending_draft is not None:
        raise HTTPException(409, "当前对话正在等待售后申请确认，请先确认或取消售后草稿")

    paused_row = session.scalars(
        select(ConversationPausedTurn).where(
            ConversationPausedTurn.conversation_id == row.id,
            ConversationPausedTurn.request_id == payload.request_id,
            ConversationPausedTurn.user_id == user.id,
            ConversationPausedTurn.tenant_id == user.tenant_id,
        )
    ).one_or_none()
    if paused_row is None:
        raise HTTPException(409, "找不到可继续的暂停任务，请刷新对话")
    if paused_row.status != "PAUSED" or paused_row.pause_version != payload.pause_version:
        raise HTTPException(409, "该暂停回答正在继续、已更新或已停止，请勿重复操作")

    now = datetime.now(timezone.utc)
    stale_before = now - STALE_LEASE
    new_lock_id = uuid4().hex

    conv_updated = session.execute(
        update(Conversation)
        .where(
            Conversation.id == row.id,
            Conversation.user_id == user.id,
            Conversation.tenant_id == user.tenant_id,
            Conversation.pending_draft.is_(None),
            or_(
                Conversation.active_request_id.is_(None),
                Conversation.updated_at < stale_before,
            ),
        )
        .values(active_request_id=new_lock_id, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount

    pause_updated = session.execute(
        update(ConversationPausedTurn)
        .where(
            ConversationPausedTurn.id == paused_row.id,
            ConversationPausedTurn.user_id == user.id,
            ConversationPausedTurn.tenant_id == user.tenant_id,
            ConversationPausedTurn.request_id == payload.request_id,
            ConversationPausedTurn.pause_version == payload.pause_version,
            ConversationPausedTurn.status == "PAUSED",
        )
        .values(status="CONTINUING", updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount

    if conv_updated != 1 or pause_updated != 1:
        session.rollback()
        raise HTTPException(409, "该暂停回答已在其他窗口处理，请刷新对话")

    # 仅加载早于本轮的前序 complete 历史消息，绝不重复写入本轮已落库的 pending user 消息！
    complete_rows = [
        item
        for item in saved_messages(session, row.id)
        if item.status == "complete"
        and item.role != "system"
        and item.request_id != paused_row.request_id
    ]
    session.commit()
    return ChatTurn(
        conversation_id=row.id,
        title=row.title,
        request_id=paused_row.request_id,
        messages=[],
        lock_id=new_lock_id,
        question=paused_row.question,
        history_records=complete_rows,
        pause_version=paused_row.pause_version,
        is_continuing=True,
        prior_partial_text=paused_row.partial_text,
    )


async def begin_continue_turn(
    session: Session,
    user: User,
    payload: AgentContinueInput,
    checkpointer,
) -> ChatTurn:
    """开启“继续回答”流前的鉴权、检查点完整性核验与双表原子抢锁。"""
    row = await run_in_threadpool(owned_conversation, session, user, payload.conversation_id)
    paused_row = await run_in_threadpool(
        lambda: session.scalars(
            select(ConversationPausedTurn).where(
                ConversationPausedTurn.conversation_id == row.id,
                ConversationPausedTurn.request_id == payload.request_id,
                ConversationPausedTurn.user_id == user.id,
                ConversationPausedTurn.tenant_id == user.tenant_id,
            )
        ).one_or_none()
    )
    if paused_row is None:
        raise HTTPException(409, "找不到可继续的暂停任务，请刷新对话")
    if paused_row.status != "PAUSED" or paused_row.pause_version != payload.pause_version:
        raise HTTPException(409, "该暂停回答正在继续、已更新或已停止，请勿重复操作")

    cp_unavailable, cp_values, cp_interrupt = await _inspect_checkpoint(checkpointer, row.id)
    valid_pause_cp = (
        not cp_unavailable
        and cp_interrupt is not None
        and cp_interrupt.get("kind") == "user_pause"
        and cp_interrupt.get("request_id") == payload.request_id
        and (cp_values or {}).get("request_id") == payload.request_id
    )
    if not valid_pause_cp:
        logger.error(
            "检测到回答暂停快照缺失或不匹配 conversation_id=%s request_id=%s",
            row.id,
            payload.request_id,
        )
        report_control_diagnostic(
            stage="pause_continue",
            event="pause_continue_checkpoint_missing",
            conversation_id=row.id,
            request_id=payload.request_id,
            reason="回答暂停快照已丢失或不可恢复",
        )
        raise HTTPException(
            409,
            "回答暂停快照已丢失或不可恢复，无法继续生成；请点击停止回答后重新提问",
        )

    return await run_in_threadpool(_acquire_continue_tx, session, user, payload)


def release_continue_lock_on_error(session: Session, turn: ChatTurn) -> None:
    """当继续回答流中途遇到上游错误或客户端网络意外断连时：回退回 PAUSED 并释放执行锁，避免会话卡死在 CONTINUING。"""
    if turn.finished:
        return
    session.rollback()
    now = datetime.now(timezone.utc)
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == lock_id,
        )
        .values(active_request_id=None, updated_at=now)
        .execution_options(synchronize_session=False)
    )
    session.execute(
        update(ConversationPausedTurn)
        .where(
            ConversationPausedTurn.conversation_id == turn.conversation_id,
            ConversationPausedTurn.request_id == turn.request_id,
            ConversationPausedTurn.status == "CONTINUING",
        )
        .values(status="PAUSED", updated_at=now)
        .execution_options(synchronize_session=False)
    )
    session.commit()
    turn.finished = True


def finalize_stopped_turn_in_db(
    session: Session,
    user: User,
    conversation_id: str,
    request_id: str,
    partial_text: str | None = None,
    lock_id: str | None = None,
) -> str:
    """在数据库内将运行中或已暂停的指定轮次原子收尾为已停止（保留已有文字并标为 interrupted，不污染后续上下文）。"""
    session.rollback()
    row = owned_conversation(session, user, conversation_id)
    now = datetime.now(timezone.utc)

    paused_row = session.scalars(
        select(ConversationPausedTurn).where(
            ConversationPausedTurn.conversation_id == row.id,
            ConversationPausedTurn.request_id == request_id,
        )
    ).one_or_none()

    if paused_row is not None and paused_row.status == "COMPLETED":
        raise HTTPException(409, "当前回答已完成，无法停止")

    final_partial = (
        partial_text
        if partial_text is not None
        else (paused_row.partial_text if paused_row is not None else "")
    )

    if paused_row is not None and paused_row.status == "STOPPED":
        return paused_row.partial_text

    if paused_row is not None:
        updated = session.execute(
            update(ConversationPausedTurn)
            .where(
                ConversationPausedTurn.id == paused_row.id,
                ConversationPausedTurn.status != "COMPLETED",
            )
            .values(status="STOPPED", partial_text=final_partial, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if updated != 1:
            session.rollback()
            raise HTTPException(409, "当前回答已完成，无法停止")
    else:
        # 从未暂停直接点击停止：核验该 request_id 尚未完成
        msgs = list(
            session.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.conversation_id == row.id,
                    ConversationMessage.request_id == request_id,
                )
            ).all()
        )
        if not msgs or all(m.status == "complete" for m in msgs):
            raise HTTPException(409, "当前回答已完成或不存在，无法停止")
        u_msg = next((m for m in msgs if m.role == "user"), None)
        session.add(
            ConversationPausedTurn(
                id=uuid4().hex,
                tenant_id=user.tenant_id,
                user_id=user.id,
                conversation_id=row.id,
                request_id=request_id,
                pause_version=1,
                status="STOPPED",
                question=u_msg.message if u_msg is not None else "",
                partial_text=final_partial,
                completed_rounds=0,
                created_at=now,
                updated_at=now,
            )
        )

    # 释放属于本轮（或当前无活跃流）的会话锁
    lock_cond = (
        Conversation.active_request_id == lock_id
        if lock_id
        else or_(
            Conversation.active_request_id == request_id,
            Conversation.active_request_id.is_not(None),
        )
    )
    if lock_id or row.pending_draft is None:
        session.execute(
            update(Conversation)
            .where(Conversation.id == row.id, lock_cond)
            .values(active_request_id=None, updated_at=now)
            .execution_options(synchronize_session=False)
        )

    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.conversation_id == row.id,
            ConversationMessage.request_id == request_id,
            ConversationMessage.status == "pending",
        )
        .values(status="interrupted")
    )

    has_stop_assistant = session.scalars(
        select(ConversationMessage).where(
            ConversationMessage.conversation_id == row.id,
            ConversationMessage.request_id == request_id,
            ConversationMessage.role == "assistant",
            ConversationMessage.status == "interrupted",
        )
    ).first()
    if has_stop_assistant is None:
        session.add(
            ConversationMessage(
                conversation_id=row.id,
                request_id=request_id,
                role="assistant",
                message=final_partial,
                content={
                    "role": "assistant",
                    "content": final_partial,
                    "error": "已停止回答",
                    "stopped": True,
                },
                status="interrupted",
                created_at=now,
            )
        )
    session.commit()
    return final_partial


async def stop_turn_by_user(
    session: Session,
    user: User,
    payload: AgentPauseControlInput,
    checkpointer,
) -> AgentControlResult:
    """用户点击“停止回答”控制接口：若仍在运行则发信号令流主动退出收尾；若已处于暂停态则直接原子终止并清理快照。"""
    row = await run_in_threadpool(owned_conversation, session, user, payload.conversation_id)
    if row.pending_draft is not None:
        raise HTTPException(409, "当前对话正在等待售后申请确认，请点击取消申请而非停止回答")

    ctrl = get_owned_run_controller(
        tenant_id=user.tenant_id,
        user_id=user.id,
        conversation_id=row.id,
        request_id=payload.request_id,
    )
    if ctrl is not None:
        ctrl.request_stop()
        # 短暂等待运行流自行收尾（TestClient 同步流或异步并发流均安全）
        for _ in range(30):
            if (
                get_owned_run_controller(
                    tenant_id=user.tenant_id,
                    user_id=user.id,
                    conversation_id=row.id,
                    request_id=payload.request_id,
                )
                is None
            ):
                break
            await asyncio.sleep(0.02)

    final_partial = await run_in_threadpool(
        finalize_stopped_turn_in_db,
        session,
        user,
        row.id,
        payload.request_id,
        None,
        ctrl.lock_id if ctrl is not None else None,
    )
    if checkpointer is not None:
        try:
            await checkpointer.adelete_thread(row.id)
        except Exception:
            logger.exception("停止回答清理检查点异常 conversation_id=%s", row.id)

    return AgentControlResult(
        status="stopped",
        conversation_id=row.id,
        request_id=payload.request_id,
        pause_version=1,
        partial_text=final_partial,
    )


def release_resume_lock(session: Session, turn: ChatTurn) -> None:
    """恢复执行中途异常或客户端断连时：仅释放本人仍持有的执行锁，保留已冻结决策与草稿供重试或对账补偿。"""
    if turn.finished:
        return
    session.rollback()
    lock_id = getattr(turn, "lock_id", None) or turn.request_id
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == lock_id,
        )
        .values(active_request_id=None, updated_at=datetime.now(timezone.utc))
        .execution_options(synchronize_session=False)
    )
    session.commit()
    turn.finished = True


def _try_acquire_repair_lock(session: Session, row: Conversation) -> str | None:
    """在对账补偿写库前，按读到的空锁或过期锁值原子抢占临时修复锁；活跃锁未过期时绝不接管。"""
    now = datetime.now(timezone.utc)
    stale_before = now - STALE_LEASE
    repair_lock = uuid4().hex
    cond = (
        Conversation.active_request_id.is_(None)
        if row.active_request_id is None
        else (
            (Conversation.active_request_id == row.active_request_id)
            & (Conversation.updated_at < stale_before)
        )
    )
    acquired = session.execute(
        update(Conversation)
        .where(Conversation.id == row.id, cond)
        .values(active_request_id=repair_lock, updated_at=now)
        .execution_options(synchronize_session=False)
    ).rowcount
    if acquired != 1:
        session.rollback()
        return None
    session.commit()
    return repair_lock


async def reconcile_conversation_state(
    session: Session,
    conversation_id: str,
    checkpointer,
    current_user: User | None = None,
) -> dict:
    """核对并修复业务库（Conversation / ConversationTicketDraft / Ticket）与 LangGraph 检查点之间的跨库一致性。

    返回可直接解包进 `ConversationDetail` 的字典：`{"pending_draft": ..., "draft_status": ..., "can_cancel": ...}`。
    """
    row = await run_in_threadpool(session.get, Conversation, conversation_id)
    if row is None:
        return {"pending_draft": None, "draft_status": None, "can_cancel": False}

    now = datetime.now(timezone.utc)
    row_updated = (
        row.updated_at.replace(tzinfo=timezone.utc)
        if row.updated_at.tzinfo is None
        else row.updated_at
    )
    has_active_lock = row.active_request_id is not None and row_updated >= (now - STALE_LEASE)

    def _load_draft_and_ticket():
        session.expire_all()
        conv = session.get(Conversation, conversation_id)
        latest = session.scalars(
            select(ConversationTicketDraft)
            .where(ConversationTicketDraft.conversation_id == conversation_id)
            .order_by(ConversationTicketDraft.created_at.desc())
        ).first()
        matched_ticket = None
        if latest is not None:
            matched_ticket = session.scalars(
                select(Ticket).where(
                    Ticket.tenant_id == latest.tenant_id,
                    Ticket.customer_id == latest.user_id,
                    Ticket.idempotency_key == latest.idempotency_key,
                )
            ).one_or_none()
        latest_paused = session.scalars(
            select(ConversationPausedTurn)
            .where(
                ConversationPausedTurn.conversation_id == conversation_id,
                ConversationPausedTurn.status.in_(("PAUSING", "PAUSED", "CONTINUING")),
            )
            .order_by(ConversationPausedTurn.updated_at.desc())
        ).first()
        return conv, latest, matched_ticket, latest_paused

    row, latest_draft, matched_ticket, latest_paused = await run_in_threadpool(
        _load_draft_and_ticket
    )
    cp_unavailable, cp_values, cp_interrupt = await _inspect_checkpoint(
        checkpointer, conversation_id
    )

    # 存在未过期的活跃执行锁时，绝不抢锁干预正在运行的流，仅只读报告当前状态
    if has_active_lock:
        if latest_draft is not None and latest_draft.status in {
            "PENDING",
            "CONFIRMING",
            "CANCELLING",
        }:
            return {
                "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
                "draft_status": latest_draft.status,
                "can_cancel": False,
                "paused_turn": None,
            }
        if row.pending_draft:
            return {
                "pending_draft": PendingTicketDraft(**public_draft_dict(row.pending_draft)),
                "draft_status": "PENDING",
                "can_cancel": False,
                "paused_turn": None,
            }
        if latest_paused is not None:
            p_status: Literal["PAUSING", "CONTINUING"] = (
                "PAUSING" if latest_paused.status == "PAUSING" else "CONTINUING"
            )
            return {
                "pending_draft": None,
                "draft_status": None,
                "can_cancel": False,
                "paused_turn": PausedTurnView(
                    request_id=latest_paused.request_id,
                    pause_version=latest_paused.pause_version,
                    status=p_status,
                    question=latest_paused.question,
                    partial_text=latest_paused.partial_text,
                    can_continue=False,
                    can_stop=True,
                ),
            }
        return {
            "pending_draft": None,
            "draft_status": None,
            "can_cancel": False,
            "paused_turn": None,
        }

    # 情况 1：图已在检查点暂停，但业务库尚未提交 PENDING 决策记录（pause_turn 写库前崩溃）
    cp_draft = (cp_values or {}).get("pending_draft") if isinstance(cp_values, dict) else None
    if (
        not cp_unavailable
        and cp_interrupt is not None
        and isinstance(cp_draft, dict)
        and cp_draft.get("draft_id")
        and (latest_draft is None or latest_draft.draft_id != cp_draft.get("draft_id"))
    ):
        def _backfill_paused_draft():
            conv = session.get(Conversation, conversation_id)
            req_id = cp_draft.get("request_id") or ""
            already_for_req = session.scalars(
                select(ConversationTicketDraft).where(
                    ConversationTicketDraft.conversation_id == conversation_id,
                    ConversationTicketDraft.request_id == req_id,
                )
            ).first()
            has_pending_msg = session.scalars(
                select(ConversationMessage).where(
                    ConversationMessage.conversation_id == conversation_id,
                    ConversationMessage.request_id == req_id,
                    ConversationMessage.status == "pending",
                )
            ).first()
            if already_for_req is not None or has_pending_msg is None:
                return None
            lock = _try_acquire_repair_lock(session, conv)
            if not lock:
                return None
            ts = datetime.now(timezone.utc)
            session.add(
                ConversationTicketDraft(
                    draft_id=cp_draft["draft_id"],
                    tenant_id=conv.tenant_id,
                    user_id=conv.user_id,
                    conversation_id=conv.id,
                    request_id=req_id,
                    order_id=cp_draft["order_id"],
                    order_no=cp_draft["order_no"],
                    tool_call_id=cp_draft["tool_call_id"],
                    idempotency_key=cp_draft["idempotency_key"],
                    status="PENDING",
                    question=cp_draft["question"],
                    ticket_id=None,
                    created_at=ts,
                    updated_at=ts,
                )
            )
            session.execute(
                update(Conversation)
                .where(Conversation.id == conv.id, Conversation.active_request_id == lock)
                .values(
                    pending_draft={**public_draft_dict(cp_draft), "request_id": req_id},
                    active_request_id=None,
                    updated_at=ts,
                )
            )
            session.commit()
            return PendingTicketDraft(**public_draft_dict(cp_draft))

        repaired_draft = await run_in_threadpool(_backfill_paused_draft)
        if repaired_draft is not None:
            return {
                "pending_draft": repaired_draft,
                "draft_status": "PENDING",
                "can_cancel": False,
            }

    # 情况 2：存在未终结的业务草稿（PENDING / CONFIRMING / CANCELLING）
    if latest_draft is not None and latest_draft.status in {
        "PENDING",
        "CONFIRMING",
        "CANCELLING",
    }:
        # 2a. CONFIRMING 且工单已在 Ticket 表真实创建 -> 复用真实工单幂等补齐消息与 CONFIRMED 状态
        if latest_draft.status == "CONFIRMING" and matched_ticket is not None:
            def _complete_from_existing_ticket():
                conv = session.get(Conversation, conversation_id)
                lock = _try_acquire_repair_lock(session, conv)
                if not lock:
                    return False
                t_view = agentticketsResult.model_validate(matched_ticket)
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": latest_draft.tool_call_id,
                    "content": json.dumps(
                        {
                            "status": "created",
                            "ticket_code": matched_ticket.code,
                            "ticket_id": matched_ticket.id,
                            "order_no": latest_draft.order_no,
                            "question": matched_ticket.question,
                        },
                        ensure_ascii=False,
                    ),
                }
                res = AgentResult(
                    route="answer",
                    order_id=latest_draft.order_id,
                    message=(
                        f"已为你提交订单 {latest_draft.order_no} 的售后申请"
                        f"（工单编号：{matched_ticket.code}），可在下方查看处理进度。"
                    ),
                    ticket=t_view,
                )
                ts = datetime.now(timezone.utc)
                _write_turn_messages_deduped(
                    session, conv.id, latest_draft.request_id, res, [tool_msg]
                )
                session.execute(
                    update(ConversationTicketDraft)
                    .where(ConversationTicketDraft.draft_id == latest_draft.draft_id)
                    .values(status="CONFIRMED", ticket_id=matched_ticket.id, updated_at=ts)
                )
                session.execute(
                    update(Conversation)
                    .where(Conversation.id == conv.id, Conversation.active_request_id == lock)
                    .values(active_request_id=None, pending_draft=None, updated_at=ts)
                )
                session.commit()
                return True

            done_ok = await run_in_threadpool(_complete_from_existing_ticket)
            if done_ok and checkpointer is not None and not cp_unavailable:
                await checkpointer.adelete_thread(conversation_id)
            return {"pending_draft": None, "draft_status": None, "can_cancel": False}

        # 2b. CONFIRMING 且尚无工单：仅在当前用户已重新鉴权且本人订单权限有效时按冻结参数与原幂等键补做
        if latest_draft.status == "CONFIRMING" and matched_ticket is None:
            if (
                current_user is not None
                and current_user.id == latest_draft.user_id
                and current_user.tenant_id == latest_draft.tenant_id
            ):
                def _compensate_confirm_with_auth():
                    if find_owned_order(session, current_user, latest_draft.order_id) is None:
                        return "REVOKED"
                    conv = session.get(Conversation, conversation_id)
                    lock = _try_acquire_repair_lock(session, conv)
                    if not lock:
                        return "LOCKED"
                    created = create_ticket(
                        session,
                        current_user,
                        agentticketsInput(
                            order_id=latest_draft.order_id,
                            question=latest_draft.question,
                        ),
                        latest_draft.idempotency_key,
                    )
                    t_view = agentticketsResult.model_validate(created)
                    tool_msg = {
                        "role": "tool",
                        "tool_call_id": latest_draft.tool_call_id,
                        "content": json.dumps(
                            {
                                "status": "created",
                                "ticket_code": created.code,
                                "ticket_id": created.id,
                                "order_no": latest_draft.order_no,
                                "question": created.question,
                            },
                            ensure_ascii=False,
                        ),
                    }
                    res = AgentResult(
                        route="answer",
                        order_id=latest_draft.order_id,
                        message=(
                            f"已为你提交订单 {latest_draft.order_no} 的售后申请"
                            f"（工单编号：{created.code}），可在下方查看处理进度。"
                        ),
                        ticket=t_view,
                    )
                    ts = datetime.now(timezone.utc)
                    _write_turn_messages_deduped(
                        session, conv.id, latest_draft.request_id, res, [tool_msg]
                    )
                    session.execute(
                        update(ConversationTicketDraft)
                        .where(ConversationTicketDraft.draft_id == latest_draft.draft_id)
                        .values(status="CONFIRMED", ticket_id=created.id, updated_at=ts)
                    )
                    session.execute(
                        update(Conversation)
                        .where(Conversation.id == conv.id, Conversation.active_request_id == lock)
                        .values(active_request_id=None, pending_draft=None, updated_at=ts)
                    )
                    session.commit()
                    return "DONE"

                outcome = await run_in_threadpool(_compensate_confirm_with_auth)
                if outcome == "DONE":
                    if checkpointer is not None and not cp_unavailable:
                        await checkpointer.adelete_thread(conversation_id)
                    return {"pending_draft": None, "draft_status": None, "can_cancel": False}
                if outcome == "REVOKED":
                    return {
                        "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
                        "draft_status": "RECOVERY_REQUIRED",
                        "can_cancel": False,
                    }
            return {
                "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
                "draft_status": "CONFIRMING",
                "can_cancel": False,
            }

        # 2c. CANCELLING：若意外查到工单则告警并转人工恢复，否则自动补齐取消终态
        if latest_draft.status == "CANCELLING":
            if matched_ticket is not None:
                logger.error(
                    "检测到 CANCELLING 状态但存在匹配工单 conversation_id=%s draft_id=%s",
                    conversation_id,
                    latest_draft.draft_id,
                )
                return {
                    "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
                    "draft_status": "RECOVERY_REQUIRED",
                    "can_cancel": False,
                }

            def _complete_cancel():
                conv = session.get(Conversation, conversation_id)
                lock = _try_acquire_repair_lock(session, conv)
                if not lock:
                    return False
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": latest_draft.tool_call_id,
                    "content": json.dumps(
                        {"status": "cancelled", "message": "用户已取消售后申请"},
                        ensure_ascii=False,
                    ),
                }
                res = AgentResult(
                    route="answer",
                    order_id=latest_draft.order_id,
                    message="已取消，未提交售后申请",
                )
                ts = datetime.now(timezone.utc)
                _write_turn_messages_deduped(
                    session, conv.id, latest_draft.request_id, res, [tool_msg]
                )
                session.execute(
                    update(ConversationTicketDraft)
                    .where(ConversationTicketDraft.draft_id == latest_draft.draft_id)
                    .values(status="CANCELLED", updated_at=ts)
                )
                session.execute(
                    update(Conversation)
                    .where(Conversation.id == conv.id, Conversation.active_request_id == lock)
                    .values(active_request_id=None, pending_draft=None, updated_at=ts)
                )
                session.commit()
                return True

            cancelled_ok = await run_in_threadpool(_complete_cancel)
            if cancelled_ok and checkpointer is not None and not cp_unavailable:
                await checkpointer.adelete_thread(conversation_id)
            return {"pending_draft": None, "draft_status": None, "can_cancel": False}

        # 2d. PENDING：核对检查点是否存在且 draft_id / request_id 完全一致
        matches_cp = (
            not cp_unavailable
            and cp_interrupt is not None
            and cp_interrupt.get("draft_id") == latest_draft.draft_id
            and (cp_values or {}).get("request_id") == latest_draft.request_id
        )
        if matches_cp:
            return {
                "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
                "draft_status": "PENDING",
                "can_cancel": False,
            }
        genuinely_missing = not cp_unavailable and cp_values is None and cp_interrupt is None
        return {
            "pending_draft": PendingTicketDraft(**public_draft_dict(latest_draft)),
            "draft_status": "RECOVERY_REQUIRED",
            "can_cancel": bool(genuinely_missing and matched_ticket is None),
        }

    # 情况 2.5：存在未终结的用户主动暂停回答记录（PAUSING / PAUSED / CONTINUING）且无活跃执行锁
    if latest_paused is not None:
        matches_pause_cp = (
            not cp_unavailable
            and cp_interrupt is not None
            and cp_interrupt.get("kind") == "user_pause"
            and cp_interrupt.get("request_id") == latest_paused.request_id
            and (cp_values or {}).get("request_id") == latest_paused.request_id
        )
        if matches_pause_cp:
            if latest_paused.status != "PAUSED":
                def _repair_pause_to_paused():
                    session.execute(
                        update(ConversationPausedTurn)
                        .where(ConversationPausedTurn.id == latest_paused.id)
                        .values(status="PAUSED", updated_at=datetime.now(timezone.utc))
                    )
                    session.execute(
                        update(Conversation)
                        .where(Conversation.id == conversation_id)
                        .values(active_request_id=None)
                    )
                    session.commit()

                await run_in_threadpool(_repair_pause_to_paused)
            return {
                "pending_draft": None,
                "draft_status": None,
                "can_cancel": False,
                "paused_turn": PausedTurnView(
                    request_id=latest_paused.request_id,
                    pause_version=latest_paused.pause_version,
                    status="PAUSED",
                    question=latest_paused.question,
                    partial_text=latest_paused.partial_text,
                    can_continue=True,
                    can_stop=True,
                ),
            }

        # 检查点快照缺失或不匹配：标记 RECOVERY_REQUIRED，禁止悄悄重提，允许用户点击“停止回答”安全退出
        logger.warning(
            "检测到暂停回答检查点缺失 conversation_id=%s request_id=%s",
            conversation_id,
            latest_paused.request_id,
        )
        report_control_diagnostic(
            stage="pause_reconcile",
            event="pause_checkpoint_missing",
            conversation_id=conversation_id,
            request_id=latest_paused.request_id,
            reason="回答暂停快照已丢失或不可恢复",
        )
        return {
            "pending_draft": None,
            "draft_status": None,
            "can_cancel": False,
            "paused_turn": PausedTurnView(
                request_id=latest_paused.request_id,
                pause_version=latest_paused.pause_version,
                status="RECOVERY_REQUIRED",
                question=latest_paused.question,
                partial_text=latest_paused.partial_text,
                can_continue=False,
                can_stop=True,
            ),
        }

    # 情况 3：业务已终结（无未完成草稿也无未完成暂停任务），但检查点仍残留旧中断 -> 隔离并清理旧断点
    if checkpointer is not None and not cp_unavailable and cp_interrupt is not None:
        await checkpointer.adelete_thread(conversation_id)

    return {
        "pending_draft": None,
        "draft_status": None,
        "can_cancel": False,
        "paused_turn": None,
    }


async def reconcile_all_unfinished_on_startup(session_factory, checkpointer) -> None:
    """应用启动时扫描存在挂起草稿、未完成决策记录或暂停任务的会话，执行无用户态的安全对账。"""
    with session_factory() as session:
        ids_from_conv = list(
            session.scalars(
                select(Conversation.id).where(Conversation.pending_draft.is_not(None))
            ).all()
        )
        ids_from_draft = list(
            session.scalars(
                select(ConversationTicketDraft.conversation_id).where(
                    ConversationTicketDraft.status.in_(("PENDING", "CONFIRMING", "CANCELLING"))
                )
            ).all()
        )
        ids_from_paused = list(
            session.scalars(
                select(ConversationPausedTurn.conversation_id).where(
                    ConversationPausedTurn.status.in_(("PAUSING", "PAUSED", "CONTINUING"))
                )
            ).all()
        )
        candidate_ids = sorted(set(ids_from_conv + ids_from_draft + ids_from_paused))

    for cid in candidate_ids:
        with session_factory() as session:
            await reconcile_conversation_state(session, cid, checkpointer, current_user=None)
