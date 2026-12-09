"""服务端维护对话历史；一轮完成后才作为下一轮的模型上下文。"""

import json
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from uuid import uuid4

from fastapi import HTTPException
from sqlalchemy import or_, select, update
from sqlalchemy.orm import Session

from ..models.conversation import Conversation, ConversationMessage
from ..models.user import User
from ..schemas.agent import AgentInput, AgentResult


@dataclass
class ChatTurn:
    """描述一次用户提问的完整生命周期上下文。

    字段说明：
    - request_id：本轮唯一请求号，用于把本轮产生的 user/system/assistant/tool 多条消息绑在一起，
      成功时批量改 complete，失败时批量改 interrupted/failed，并作为会话并发锁的持有凭证。
    - finished：幂等标记，避免 complete_turn 已成功后，finally 里的 fail_turn 再次误修改状态。
    """

    conversation_id: str
    title: str
    request_id: str
    messages: list[dict]
    finished: bool = False


def owned_conversation(session: Session, user: User, conversation_id: str) -> Conversation:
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
    return json.dumps(
        {"route": route, "order_id": order_id, "message": message},
        ensure_ascii=False,
    )


def _to_model_message(item: ConversationMessage) -> dict:
    """将数据库记录还原为发给大模型的消息；assistant 统一为标准 JSON 格式。

    为什么要把历史 assistant 还原成 JSON 而不是直接发纯文本：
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
    """首次建会话时兼容客户端传入的 history，将纯文本 assistant 同样统一为 JSON。"""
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


def begin_turn(session: Session, user: User, payload: AgentInput, prompt: str) -> ChatTurn:
    """开启一轮新对话：校验权限、抢占会话并发锁、加载历史上下文并落库本轮 user 消息。"""
    now = datetime.now(timezone.utc)
    request_id = uuid4().hex
    if payload.conversation_id:
        row = owned_conversation(session, user, payload.conversation_id)
        # 为什么加 active_request_id 并发锁 + 10 分钟超时（stale_before）：
        # - 防止用户在模型还没答完时连点发送，导致同一会话两路并发写入、历史消息交错错乱（直接返回 409）。
        # - 加 10 分钟超时兜底：如果进程异常崩溃（kill -9）没来得及执行 finally 释放锁，
        #   不加超时的话该会话会永久死锁无法再提问。
        stale_before = now - timedelta(minutes=10)
        acquired = session.execute(
            update(Conversation)
            .where(
                Conversation.id == row.id,
                or_(
                    Conversation.active_request_id.is_(None), Conversation.updated_at < stale_before
                ),
            )
            .values(active_request_id=request_id, updated_at=now)
            .execution_options(synchronize_session=False)
        ).rowcount
        if not acquired:
            raise HTTPException(409, "此对话正在回答中，请稍后再发送")
        # 把上一轮因异常崩溃遗留的 pending 消息标记为 interrupted，防止它们混入后续上下文。
        session.execute(
            update(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == row.id,
                ConversationMessage.status == "pending",
            )
            .values(status="interrupted")
        )
        # 为什么只加载 status == "complete" 且 role != "system" 的历史消息：
        # - 过滤 failed/interrupted：失败残缺的半截对话不该污染下一轮模型理解；
        # - 过滤旧 system：避免重复堆叠每一轮的系统提示词和 STREAM_FORMAT_RULE，节省 Token 且防止旧规则干扰。
        previous = [
            _to_model_message(item)
            for item in saved_messages(session, row.id)
            if item.status == "complete" and item.role != "system"
        ]
    else:
        row = Conversation(
            id=uuid4().hex,
            user_id=user.id,
            tenant_id=user.tenant_id,
            title=" ".join(payload.message.split())[:50],
            created_at=now,
            updated_at=now,
            active_request_id=request_id,
        )
        session.add(row)
        session.flush()
        # 新页面首次接入时兼容旧 history；有会话 ID 后一律使用数据库历史。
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


def complete_turn(session: Session, turn: ChatTurn, result: AgentResult) -> AgentResult:
    enriched = result.model_copy(
        update={"conversation_id": turn.conversation_id, "title": turn.title}
    )
    # 顶层 content 可直接还原成模型的历史消息；展示字段留在 answer 中。
    append_message(
        session,
        turn,
        {
            "role": "assistant",
            "content": result.message,
            "answer": {"route": result.route, "order_id": result.order_id},
        },
        result.message,
        commit=False,
    )
    session.execute(
        update(ConversationMessage)
        .where(
            ConversationMessage.request_id == turn.request_id,
            ConversationMessage.status == "pending",
        )
        .values(status="complete")
    )
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == turn.request_id,
        )
        .values(active_request_id=None, updated_at=datetime.now(timezone.utc))
    )
    session.commit()
    turn.finished = True
    return enriched


def fail_turn(
    session: Session,
    turn: ChatTurn,
    text: str = "",
    reason: str = "回答未完成",
    status: str = "failed",
) -> None:
    """本轮异常或中断时的收尾：回滚脏事务、保留已生成的半截文本、释放会话并发锁。"""
    if turn.finished:
        return
    # 为什么先 rollback：如果前一步数据库操作抛了异常，Session 可能处于失效状态，不回滚直接写库会再次报错导致锁释放失败。
    session.rollback()
    session.execute(
        update(ConversationMessage)
        .where(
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
            created_at=datetime.now(timezone.utc),
        )
    )
    # 释放锁时必须同时校验 active_request_id == turn.request_id：
    # 防止超时后已被新请求接管的锁被旧请求误释放。
    session.execute(
        update(Conversation)
        .where(
            Conversation.id == turn.conversation_id,
            Conversation.active_request_id == turn.request_id,
        )
        .values(active_request_id=None, updated_at=datetime.now(timezone.utc))
    )
    session.commit()
    turn.finished = True
