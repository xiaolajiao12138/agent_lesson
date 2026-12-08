"""订单客服问答：工具只读取登录用户的订单，模型不直接访问数据库。"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from pydantic import ValidationError
from sqlalchemy import select

from ...db import Database
from ...models.conversation import Conversation
from ...models.user import User
from ...schemas.agent import (
    AgentInput,
    AgentResult,
    ConversationDetail,
    ConversationSummary,
    SavedChatMessage,
    agentticketsInput,
    agentticketsResult,
    approveInput,
)
from ...schemas.base import ApiResponse
from ...services.agent import (
    MAX_AGENT_TURNS,
    ORDER_TOOL,
    STREAM_SYSTEM_PROMPT,
    SYSTEM_PROMPT,
    execute_order_tool,
)
from ...services.agent_stream import stream_agent_answer
from ...services.conversations import (
    append_message,
    begin_turn,
    complete_turn,
    fail_turn,
    owned_conversation,
    saved_messages,
)
from ...services.tickets import approve_ticket, create_ticket, list_tickets, read_ticket
from .auth import get_current_user

agent_router = APIRouter(prefix="/agent", tags=["智能客服"])
ticket_router = APIRouter(prefix="/tickets", tags=["人工工单"])
logger = logging.getLogger(__name__)


@agent_router.post("/answer", response_model=ApiResponse[AgentResult])
async def agentanswer(
    payload: AgentInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[AgentResult]:
    client = getattr(request.app.state, "llm_client", None)
    if client is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")

    turn = begin_turn(session, current_user, payload, SYSTEM_PROMPT)
    messages = turn.messages
    visible_order_ids: set[str] = set()

    try:
        for _ in range(MAX_AGENT_TURNS):
            try:
                response = await client.chat.completions.create(
                    model=request.app.state.settings.openai_model,
                    messages=messages,
                    tools=ORDER_TOOL,
                    tool_choice="auto",
                )
            except OpenAIError:
                logger.exception("订单客服模型请求失败")
                raise HTTPException(status_code=502, detail="问答模型暂时不可用") from None
            if not response.choices:
                raise HTTPException(status_code=502, detail="问答模型未返回结果")
            assistant_msg = response.choices[0].message
            if not assistant_msg.tool_calls:
                try:
                    result = AgentResult.model_validate_json(assistant_msg.content or "")
                except (ValidationError, ValueError):
                    raise HTTPException(status_code=502, detail="问答模型返回格式错误") from None
                if result.order_id is not None and result.order_id not in visible_order_ids:
                    raise HTTPException(502, "问答模型返回了未经核实的订单")
                return ApiResponse(data=complete_turn(session, turn, result))
            raw = assistant_msg.model_dump(exclude_none=True)
            messages.append(raw)
            append_message(session, turn, raw)
            for call in assistant_msg.tool_calls:
                observation, order_ids = execute_order_tool(
                    call.function.name, call.function.arguments, session, current_user
                )
                visible_order_ids.update(order_ids)
                raw = {"role": "tool", "tool_call_id": call.id, "content": observation}
                messages.append(raw)
                append_message(session, turn, raw)
        raise HTTPException(status_code=502, detail="问答模型未在限定轮次内完成回答")
    finally:
        if not turn.finished:
            fail_turn(session, turn)


@agent_router.post("/answer/stream")
async def agentanswer_stream(
    payload: AgentInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    if getattr(request.app.state, "llm_client", None) is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")
    turn = begin_turn(session, current_user, payload, STREAM_SYSTEM_PROMPT)
    return StreamingResponse(
        stream_agent_answer(payload, request, session, current_user, turn),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@agent_router.get("/conversations", response_model=ApiResponse[list[ConversationSummary]])
def conversation_list(session: Database, current_user: User = Depends(get_current_user)):
    rows = session.scalars(
        select(Conversation)
        .where(
            Conversation.user_id == current_user.id,
            Conversation.tenant_id == current_user.tenant_id,
        )
        .order_by(Conversation.updated_at.desc())
        .limit(100)
    ).all()
    return ApiResponse(data=[ConversationSummary.model_validate(row) for row in rows])


@agent_router.get(
    "/conversations/{conversation_id}", response_model=ApiResponse[ConversationDetail]
)
def conversation_detail(
    conversation_id: str,
    session: Database,
    current_user: User = Depends(get_current_user),
):
    row = owned_conversation(session, current_user, conversation_id)
    return ApiResponse(
        data=ConversationDetail(
            **ConversationSummary.model_validate(row).model_dump(),
            messages=[
                SavedChatMessage.model_validate(item) for item in saved_messages(session, row.id)
            ],
        )
    )


@ticket_router.post("", response_model=ApiResponse[agentticketsResult])
def agenttickets(
    payload: agentticketsInput,
    session: Database,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: User = Depends(get_current_user),
) -> ApiResponse[agentticketsResult]:
    """用户提交转人工申请后创建工单，不依赖大模型服务是否可用。"""
    idempotency_key = idempotency_key.strip()
    if not idempotency_key:
        raise HTTPException(status_code=422, detail="Idempotency-Key 不能为空")
    ticket = create_ticket(session, current_user, payload, idempotency_key)
    return ApiResponse(data=agentticketsResult.model_validate(ticket))


@ticket_router.get("", response_model=ApiResponse[list[agentticketsResult]])
def ticket_list(
    session: Database,
    ticket_id: str | None = Query(default=None, description="工单ID或编号"),
    status: str | None = Query(default=None, description="工单状态"),
    current_user: User = Depends(get_current_user),
) -> ApiResponse[list[agentticketsResult]]:
    return ApiResponse(
        data=[
            agentticketsResult.model_validate(row)
            for row in list_tickets(session, current_user, ticket_id, status)
        ]
    )


@ticket_router.get("/{ticket_id}", response_model=ApiResponse[agentticketsResult | None])
def ticket_detail(
    ticket_id: str,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[agentticketsResult | None]:
    ticket = read_ticket(session, current_user, ticket_id)
    if ticket is None:
        return ApiResponse(data=None)
    return ApiResponse(data=agentticketsResult.model_validate(ticket))


# 审批接口
@ticket_router.post("/review", response_model=ApiResponse[agentticketsResult])
def approveticket(
    payload: approveInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[agentticketsResult]:
    sub_reject_reason = payload.reject_reason.strip()
    sub_ticket_id = payload.ticket_id.strip()
    if not sub_ticket_id:
        raise HTTPException(status_code=422, detail="ticket_id 不能为空")
    # 如果拒绝原因为空，则认为是审批通过；否则认为是审批拒绝
    if not sub_reject_reason:
        return ApiResponse(
            data=approve_ticket(
                session, sub_ticket_id, True, None, current_user, expected_version=payload.version
            )
        )
    else:
        return ApiResponse(
            data=approve_ticket(
                session,
                sub_ticket_id,
                False,
                sub_reject_reason,
                current_user,
                expected_version=payload.version,
            )
        )
