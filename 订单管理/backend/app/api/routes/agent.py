"""订单客服问答：工具只读取登录用户的订单，模型不直接访问数据库。"""

import logging
from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Request
from fastapi.responses import StreamingResponse
from openai import OpenAIError
from pydantic import ValidationError

from ...db import Database
from ...models.user import User
from ...schemas.agent import (
    AgentInput,
    AgentResult,
    agentticketsInput,
    agentticketsResult,
)
from ...schemas.base import ApiResponse
from ...services.agent import MAX_AGENT_TURNS, ORDER_TOOL, SYSTEM_PROMPT, execute_order_tool
from ...services.agent_stream import stream_agent_answer
from ...services.tickets import create_ticket, list_tickets, read_ticket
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

    messages = [
        {"role": "system", "content": SYSTEM_PROMPT},
        *[item.model_dump() for item in payload.history],
        {"role": "user", "content": payload.message},
    ]
    visible_order_ids: set[str] = set()

    # 每次模型响应可能包含多个工具调用；全部执行并回传后再请求下一轮。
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
                raise HTTPException(
                    status_code=502, detail="问答模型返回了未经核实的订单"
                ) from None
            return ApiResponse(data=result)

        # 一条 assistant 消息可同时请求多个工具；只追加一次，再逐条追加工具结果。
        messages.append(assistant_msg.model_dump(exclude_none=True))
        for call in assistant_msg.tool_calls:
            observation, order_ids = execute_order_tool(
                call.function.name, call.function.arguments, session, current_user
            )
            visible_order_ids.update(order_ids)
            messages.append({"role": "tool", "tool_call_id": call.id, "content": observation})

    raise HTTPException(status_code=502, detail="问答模型未在限定轮次内完成回答")


@agent_router.post("/answer/stream")
async def agentanswer_stream(
    payload: AgentInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    if getattr(request.app.state, "llm_client", None) is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")
    return StreamingResponse(
        stream_agent_answer(payload, request, session, current_user),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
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
def ticket_list(session: Database, current_user: User = Depends(get_current_user)):
    return ApiResponse(data=[agentticketsResult.model_validate(row) for row in list_tickets(session, current_user)])


@ticket_router.get("/{ticket_id}", response_model=ApiResponse[agentticketsResult])
def ticket_detail(
    ticket_id: str,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[agentticketsResult]:
    ticket = read_ticket(session, current_user, ticket_id)
    if ticket is None:
        return ApiResponse(data=None)
    return ApiResponse(data=agentticketsResult.model_validate(ticket))
