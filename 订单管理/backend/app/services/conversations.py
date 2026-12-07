"""服务端维护对话历史；一轮完成后才作为下一轮的模型上下文。"""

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


def begin_turn(session: Session, user: User, payload: AgentInput, prompt: str) -> ChatTurn:
    now = datetime.now(timezone.utc)
    request_id = uuid4().hex
    if payload.conversation_id:
        row = owned_conversation(session, user, payload.conversation_id)
        # 同一会话只允许一个回答；超过十分钟的旧请求视为中断，可重新发起。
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
        session.execute(
            update(ConversationMessage)
            .where(
                ConversationMessage.conversation_id == row.id,
                ConversationMessage.status == "pending",
            )
            .values(status="interrupted")
        )
        previous = [
            {
                key: value
                for key, value in item.content.items()
                if key in {"role", "content", "tool_calls", "tool_call_id"}
            }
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
        previous = [item.model_dump() for item in payload.history]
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
    if turn.finished:
        return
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
