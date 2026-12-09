"""订单客服问答：工具只读取登录用户的订单，模型不直接访问数据库。"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select

from ...db import Database
from ...models.conversation import Conversation
from ...models.user import User
from ...schemas.agent import (
    AgentInput,
    ConversationDetail,
    ConversationSummary,
    SavedChatMessage,
    agentticketsInput,
    agentticketsResult,
    approveInput,
)
from ...schemas.base import ApiResponse
from ...services.agent import STREAM_SYSTEM_PROMPT
from ...services.agent_stream import stream_agent_answer
from ...services.conversations import begin_turn, owned_conversation, saved_messages
from ...services.tickets import approve_ticket, create_ticket, list_tickets, read_ticket
from .auth import get_current_user

agent_router = APIRouter(prefix="/agent", tags=["智能客服"])
ticket_router = APIRouter(prefix="/tickets", tags=["人工工单"])


@agent_router.post("/answer/stream")
async def agentanswer_stream(
    payload: AgentInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> StreamingResponse:
    """流式大模型问答接口（SSE）。

    为什么用流式（StreamingResponse + text/event-stream）而不是普通 JSON 响应：
    - 大模型生成 + 工具调用耗时较长，普通接口会让前端长时间白屏等待，也容易触发网关超时。
    - 流式接口可以边查工具边推送状态提示（status）、边生成边推送增量正文（delta），并支持前端随时中断。
    """
    # 为什么先检查 llm_client 是否存在再进入 StreamingResponse：
    # - 一旦返回 StreamingResponse，HTTP 状态码就固定为 200 了，无法再返回标准 HTTP 503 错误。
    # - 不加这个前置校验：未配置 API Key 时会进入流内部才报错，前端拿不到标准 503 错误包，排查成本高。
    if getattr(request.app.state, "llm_client", None) is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")

    # 为什么在返回 StreamingResponse 之前就调用 begin_turn：
    # - begin_turn 会校验会话归属（404）并抢占并发锁（409）。
    # - 不放在流外部提前执行：权限校验失败或并发冲突就无法以 HTTP 404/409 返回，而是会在 200 流里炸开。
    turn = begin_turn(session, current_user, payload, STREAM_SYSTEM_PROMPT)
    return StreamingResponse(
        stream_agent_answer(payload, request, session, current_user, turn),
        media_type="text/event-stream",
        # 为什么要加这两个响应头：
        # - Cache-Control: no-cache：防止浏览器或代理缓存 SSE 流，否则可能读到旧响应或卡住不刷新。
        # - X-Accel-Buffering: no：告诉 Nginx 等反向代理不要攒满缓冲区再转发；不加会导致打字机效果失效，所有字卡到最后一次性弹出。
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@agent_router.get("/conversations", response_model=ApiResponse[list[ConversationSummary]])
def conversation_list(session: Database, current_user: User = Depends(get_current_user)):
    """查询当前登录用户的历史会话列表（按最近活跃时间倒序）。"""
    rows = session.scalars(
        select(Conversation)
        .where(
            # 为什么必须同时按 user_id 和 tenant_id 过滤：
            # - 防止越权查看到其他账号或其他租户的对话记录；不加会导致严重的数据串号/隐私泄露。
            Conversation.user_id == current_user.id,
            Conversation.tenant_id == current_user.tenant_id,
        )
        .order_by(Conversation.updated_at.desc())
        # 限制最多返回 100 条：防止长期使用后历史会话过多拖慢列表接口和前端渲染。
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
    """查询单个会话的完整消息记录（含系统消息、工具调用与最终回答，便于前端恢复和问题排查）。"""
    # 通过 owned_conversation 校验归属权：不校验的话，别人猜到 conversation_id 就能偷看聊天记录。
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
