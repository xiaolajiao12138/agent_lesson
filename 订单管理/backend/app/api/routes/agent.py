"""订单客服问答与人工工单路由：工具只读取登录用户的订单，模型不直接访问数据库。

【模块作用】
- 提供智能客服核心交互入口：流式问答（SSE）、历史会话列表查询、单会话消息详情回放。
- 提供转人工闭环入口：客户幂等提交工单、工单列表筛选、工单详情查询、管理员审批工单。
- 严格遵守“路由层薄、服务层厚”的分层设计：路由层只负责参数校验、身份注入、HTTP 响应封装，
  具体事务控制、大模型编排、会话锁与工单状态机全部委托给 `services/` 层处理。

【核心架构权衡（为什么这样设计）】
1. 依赖注入鉴权（`Depends(get_current_user)`）：
   - 替代方案：全局鉴权中间件（需手动维护白名单路径）或在每个函数里手动解析 Header。
   - 选用原因：FastAPI 依赖注入可精确到单个路由，自动把 `User` 对象注入函数参数并写入 OpenAPI 文档，
     同时确保身份信息 100% 来自后端凭证而非前端伪造的请求体字段。
2. 统一响应包（`response_model=ApiResponse[...]`）：
   - 替代方案：直接返回裸模型对象或手写 `dict`。
   - 选用原因：自动执行 Pydantic 字段裁剪与序列化校验，防止数据库 ORM 敏感字段意外泄漏，
     且前端只需一套统一的 `{code, message, data}` 拦截逻辑即可解析所有接口。
"""

from typing import Annotated

from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request
from fastapi.responses import StreamingResponse
from sqlalchemy import select
from starlette.concurrency import run_in_threadpool

from ...db import Database
from ...models.conversation import Conversation
from ...models.user import User
from ...schemas.agent import (
    AgentContinueInput,
    AgentControlResult,
    AgentInput,
    AgentPauseControlInput,
    AgentResumeInput,
    ConversationDetail,
    ConversationSummary,
    SavedChatMessage,
    agentticketsInput,
    agentticketsResult,
    approveInput,
)
from ...schemas.base import ApiResponse
from ...services.agent import STREAM_SYSTEM_PROMPT
from ...services.agent_stream import (
    stream_agent_answer,
    stream_agent_continue,
    stream_agent_resume,
)
from ...services.conversations import (
    begin_continue_turn,
    begin_resume_turn,
    begin_turn,
    owned_conversation,
    reconcile_conversation_state,
    request_pause_turn,
    saved_messages,
    stop_turn_by_user,
)
from ...services.tickets import approve_ticket, create_ticket, list_tickets, read_ticket
from .auth import get_current_user

# 将同一协作链路拆成两个独立 APIRouter（/agent 与 /tickets）：
# - 作用：在保持“客服问答 -> 转人工工单”逻辑内聚在同一文件的同时，对外暴露语义清晰的 REST 资源路径和 Swagger 分组标签。
# - 替代方案：也可以拆到单独的 tickets.py 路由文件；当前工单接口数量少，放一起便于学习对照完整客服闭环。
agent_router = APIRouter(prefix="/agent", tags=["智能客服"])
ticket_router = APIRouter(prefix="/tickets", tags=["人工工单"])


def check_stream_rate_limiter(
    request: Request, current_user: User = Depends(get_current_user)
) -> User:
    allowed, retry_after = request.app.state.stream_limiter.allow(current_user.id)
    if not allowed:
        raise HTTPException(
            status_code=429,
            detail=f"提问过于频繁，请{retry_after}秒后再试",
            headers={"Retry-After": str(retry_after)},
        )
    return current_user


@agent_router.post("/answer/stream")
async def agentanswer_stream(
    payload: AgentInput,
    request: Request,
    session: Database,
    current_user: User = Depends(check_stream_rate_limiter),
) -> StreamingResponse:
    """流式大模型问答接口（SSE）。

    【作用是什么】
    - 接收用户提问与可选的历史会话 ID，开启一轮受并发锁保护的会话上下文，
      并通过 Server-Sent Events（SSE）持续向前端推送工具调用状态与增量生成的回答文本。

    【类似的方法 / 替代方案】
    1. 普通一次性 JSON 接口：等模型与工具全部跑完再返回，实现最简单，但首字延迟高（TTFT 差），容易触发网关超时。
    2. WebSocket 全双工长连接：支持双向实时通信（如语音对话、随时打断插话），但需要维护连接状态、心跳重连与代理升级，架构更重。
    3. HTTP 短轮询（提交任务拿 task_id -> 前端定时轮询结果）：兼容性最好，但请求冗余、实时打字机体验差。

    【为什么用流式（StreamingResponse + text/event-stream）而不是其他方案】
    - 大模型生成 + 工具调用耗时较长，普通接口会让前端长时间白屏等待，也容易触发网关超时。
    - 客服问答本质是“客户端发一次请求 -> 服务端单向流式推回”，SSE 基于纯 HTTP，无需额外协议握手、天然适配浏览器 `fetch` 流式读取，
      可以边查工具边推送状态提示（status）、边生成边推送增量正文（delta），并支持前端通过 `AbortController` 随时中断。
    """
    # 为什么先检查 llm_client 是否存在再进入 StreamingResponse：
    # - 一旦返回 StreamingResponse，HTTP 状态码就固定为 200 了，无法再返回标准 HTTP 503 错误。
    # - 不加这个前置校验：未配置 API Key 时会进入流内部才报错，前端拿不到标准 503 错误包，排查成本高。
    if getattr(request.app.state, "llm_client", None) is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")

    if payload.conversation_id:
        await run_in_threadpool(owned_conversation, session, current_user, payload.conversation_id)
        await reconcile_conversation_state(
            session,
            payload.conversation_id,
            getattr(request.app.state, "checkpointer", None),
            current_user,
        )

    # 为什么在返回 StreamingResponse 之前就调用 begin_turn：
    # - begin_turn 会校验会话归属（404）、待确认草稿互斥（409）并抢占并发锁（409）。
    # - 不放在流外部提前执行：权限校验失败或并发冲突就无法以 HTTP 404/409 返回，而是会在 200 流里炸开。
    turn = await run_in_threadpool(begin_turn, session, current_user, payload, STREAM_SYSTEM_PROMPT)
    return StreamingResponse(
        stream_agent_answer(payload, request, session, current_user, turn),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@agent_router.post("/answer/resume")
async def agentanswer_resume(
    payload: AgentResumeInput,
    request: Request,
    session: Database,
    current_user: User = Depends(check_stream_rate_limiter),
) -> StreamingResponse:
    """人工确认或取消售后工单草稿的断点恢复流式接口（SSE）。"""
    checkpointer = getattr(request.app.state, "checkpointer", None)
    await run_in_threadpool(owned_conversation, session, current_user, payload.conversation_id)
    await reconcile_conversation_state(
        session, payload.conversation_id, checkpointer, current_user
    )
    turn = await begin_resume_turn(session, current_user, payload, checkpointer)
    return StreamingResponse(
        stream_agent_resume(payload, request, session, current_user, turn),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@agent_router.post("/answer/pause", response_model=ApiResponse[AgentControlResult])
def agentanswer_pause(
    payload: AgentPauseControlInput,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[AgentControlResult]:
    """用户主动暂停当前回答的独立控制通道接口（区分 pausing 已受理与 paused 已落盘，不直接 abort 原 SSE）。"""
    result = request_pause_turn(session, current_user, payload)
    return ApiResponse(data=result)


@agent_router.post("/answer/continue")
async def agentanswer_continue(
    payload: AgentContinueInput,
    request: Request,
    session: Database,
    current_user: User = Depends(check_stream_rate_limiter),
) -> StreamingResponse:
    """用户点击“继续回答”从已确认暂停断点恢复生成的流式接口（SSE）。"""
    if getattr(request.app.state, "llm_client", None) is None:
        raise HTTPException(status_code=503, detail="问答模型尚未配置")
    checkpointer = getattr(request.app.state, "checkpointer", None)
    await run_in_threadpool(owned_conversation, session, current_user, payload.conversation_id)
    turn = await begin_continue_turn(session, current_user, payload, checkpointer)
    return StreamingResponse(
        stream_agent_continue(payload, request, session, current_user, turn),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@agent_router.post("/answer/stop", response_model=ApiResponse[AgentControlResult])
async def agentanswer_stop(
    payload: AgentPauseControlInput,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
) -> ApiResponse[AgentControlResult]:
    """用户主动停止运行中或已暂停的回答（保留已有文字标记已停止，释放资源并禁止旧恢复请求）。"""
    checkpointer = getattr(request.app.state, "checkpointer", None)
    result = await stop_turn_by_user(session, current_user, payload, checkpointer)
    return ApiResponse(data=result)


@agent_router.get("/conversations", response_model=ApiResponse[list[ConversationSummary]])
def conversation_list(session: Database, current_user: User = Depends(get_current_user)):
    """查询当前登录用户的历史会话列表（按最近活跃时间倒序）。

    【作用是什么】
    - 为左侧历史会话栏提供摘要列表（含会话 ID、标题、活跃时间等），不包含具体聊天消息明细以减少传输体积。

    【类似的方法 / 替代方案】
    - 多租户隔离方面：类似方案还有独立数据库（Database-per-Tenant）或独立 Schema（Schema-per-Tenant）；
      本项目采用“共享表 + 行级 `tenant_id` & `user_id` 过滤”，最适合轻量 SQLite 架构，运维和迁移成本最低。
    - 数据裁剪方面：替代方案是做完整的分页接口（`page/page_size` 或游标分页）；
      当前侧边栏展示最近 100 条已完全满足学习与常规使用场景，实现更简洁。
    """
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
async def conversation_detail(
    conversation_id: str,
    request: Request,
    session: Database,
    current_user: User = Depends(get_current_user),
):
    """查询单个会话的完整消息记录与待确认售后草稿状态（支持跨刷新恢复确认卡片）。"""
    row = await run_in_threadpool(owned_conversation, session, current_user, conversation_id)
    draft_state = await reconcile_conversation_state(
        session,
        row.id,
        getattr(request.app.state, "checkpointer", None),
        current_user,
    )

    def _load_detail() -> ConversationDetail:
        session.expire_all()
        fresh_row = owned_conversation(session, current_user, conversation_id)
        return ConversationDetail(
            **ConversationSummary.model_validate(fresh_row).model_dump(),
            messages=[
                SavedChatMessage.model_validate(item)
                for item in saved_messages(session, fresh_row.id)
            ],
            **draft_state,
        )

    return ApiResponse(data=await run_in_threadpool(_load_detail))


@ticket_router.post("", response_model=ApiResponse[agentticketsResult])
def agenttickets(
    payload: agentticketsInput,
    session: Database,
    idempotency_key: Annotated[str, Header(alias="Idempotency-Key", min_length=1, max_length=128)],
    current_user: User = Depends(get_current_user),
) -> ApiResponse[agentticketsResult]:
    """用户提交转人工申请后创建工单，不依赖大模型服务是否可用。

    【作用是什么】
    - 接收用户问题描述与可选订单 ID，结合请求头中的 `Idempotency-Key` 幂等创建待审批工单，返回新建或已存在的工单记录。
    - 故意与大模型客户端解耦：即使 LLM API 故障或欠费，客户依然可以顺利转人工，保障客服兜底链路可用。

    【类似的方法 / 替代方案】
    1. 仅靠前端按钮禁用（Loading 防抖）：无法防止网络超时重试、双击绕过或刷新后重发，可靠性不足。
    2. 后端基于 Redis 分布式锁 / 请求体哈希短时去重：引入额外缓存中间件，且需要自己判断“相同内容到底是重试还是用户真想再提一单”。
    3. 业界标准的 `Idempotency-Key` HTTP 请求头（如 Stripe/支付宝模式）：由客户端为每次提交意图生成唯一键，
       后端结合数据库唯一约束保证同一键只建一单、网络重试安全回放。

    【为什么要用这个方法】
    - 无需 Redis 等外部组件，仅凭请求头 + SQLite 唯一索引就能实现工业级的写接口幂等性，非常适合学习分布式防重设计。
    """
    # FastAPI 的 min_length=1 只校验字符串长度，拦不住纯空格（如 "   "），因此必须 strip 后二次校验。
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
    """按条件查询当前登录用户可见的工单列表。

    【作用是什么】
    - 支持按工单 ID/编号模糊搜索以及按工单状态精确筛选。
    - 权限隔离在服务层 `list_tickets -> visible_tickets` 内自动生效：普通客户只看自己的工单，管理员可看本租户全部工单。

    【类似的方法 / 替代方案】
    - 也可以拆分 `/tickets/my`（客户端）和 `/admin/tickets`（管理端）两套接口，或者使用 POST 传复杂查询条件 JSON。
    - 当前筛选维度少且语义纯粹是“读取资源”，用 RESTful `GET + Query` 参数最标准，也方便浏览器调试和代理缓存语义表达。
    """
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
    """按工单 ID 或展示编号（如 TKT-...）查询单条工单详情。

    【作用是什么】
    - 用于前端详情抽屉或按编号精准查单；查询范围同样受当前用户的角色与租户边界限制。

    【类似的方法 / 替代方案】
    - 查不到记录时，严格 REST 风格通常会抛出 `HTTPException(404)`；
      这里返回 `200 + ApiResponse(data=None)`，让前端可以直接把“未查到”当成空态展示，而不会触发全局 HTTP 错误弹窗。
    """
    ticket = read_ticket(session, current_user, ticket_id)
    if ticket is None:
        return ApiResponse(data=None)
    return ApiResponse(data=agentticketsResult.model_validate(ticket))


# 审批接口
@ticket_router.post("/review", response_model=ApiResponse[agentticketsResult])
def approveticket(
    payload: approveInput, session: Database, current_user: User = Depends(get_current_user)
) -> ApiResponse[agentticketsResult]:
    """管理员审批工单接口（支持通过与拒绝，并携带乐观锁版本号防并发覆盖）。

    【作用是什么】
    - 接收待审批的 `ticket_id`、可选拒绝原因 `reject_reason` 及前端读取到的工单版本号 `version`，
      调用服务层 `approve_ticket` 执行角色校验、状态机流转（`pending_review -> approved/rejected`）和并发冲突检查。

    【类似的方法 / 替代方案】
    1. 拆分为两个动作路由：`POST /tickets/{id}/approve` 和 `POST /tickets/{id}/reject`，语义更明确。
    2. 在同一个请求体里显式增加布尔字段 `approved: bool` 与 `reject_reason: str | None`。
    - 当前方案通过“是否填写拒绝原因”自动推导通过/拒绝，减少了前端表单字段数量，简化了单弹窗审批交互。
    """
    sub_reject_reason = payload.reject_reason.strip()
    sub_ticket_id = payload.ticket_id.strip()
    if not sub_ticket_id:
        raise HTTPException(status_code=422, detail="ticket_id 不能为空")
    # 如果拒绝原因为空，则认为是审批通过；否则认为是审批拒绝。
    # 同时透传 expected_version=payload.version 给服务层做乐观锁比对，避免两名管理员同时审批同一工单。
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
