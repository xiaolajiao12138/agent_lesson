"""流式 Agent 编排引擎：执行多轮 Tool Calling 循环，并通过 SSE 向前端实时推送增量正文与状态事件。

【模块作用】
本模块是整个 AI Agent 后端最核心的“执行与调度中枢”，串联起大模型流式推理、Function Calling 工具循环、
增量 JSON 解析（`json_stream.py`）、前端 SSE 实时推送以及数据库会话持久化（`conversations.py`）：
1. 构造本轮推理上下文（复用历史会话或无状态历史），从历史工具记录中重建“已核实订单 ID 白名单”。
2. 对“转人工”等确定性高意图口令实施快速短路（Fast-Path），绕过模型直接返回结果。
3. 执行最多 `MAX_AGENT_TURNS` 轮的原生 Function Calling 循环（Thought -> Tool Call -> Observation -> Answer）：
   - 当模型决定调工具时：按 `part.index` 聚合流式分片、校验完整性、在后台线程池执行只读工具并将结果写回上下文；
   - 当模型直接回答时：通过 `StreamAnswerParser` 边接收流式 JSON 边增量解包 `message` 正文，只把纯自然语言推给前端。
4. 统一管理 SSE 协议帧输出（`conversation` / `status` / `delta` / `done` / `error`）、异常分级降级、
   以及客户端中断取消时的 `CancelScope(shield=True)` 防锁泄漏兜底落库。

【类似的方法 / 替代方案】
1. Agent 编排方式：
   - 方案 A（当前采用）：使用 LangGraph `StateGraph` 编排 `START -> model ↔ tools -> END` 条件边循环，
     通过 `StreamWriter` 实时桥接自定义 SSE 帧与背压同步。
   - 方案 B（纯手写循环）：不引入状态图，直接在异步生成器中用 `for` 循环串联模型流与工具执行。
   - 方案 C（高层封装框架）：使用 LangChain `AgentExecutor`、OpenAI Agents SDK 或 AutoGen。
2. 服务端推送协议：
   - 方案 A（当前采用）：SSE（Server-Sent Events，`text/event-stream`）单向 HTTP 流式响应。
   - 方案 B（WebSocket）：全双工长连接，适合高频双向交互（如实时语音打断、协同编辑），但部署与重连复杂度更高。
   - 方案 C（非流式阻塞 HTTP）：等所有工具和回答全部生成完毕后一次性返回 JSON，实现最简单但首字延迟（TTFT）极差。
3. 流式输出架构：
   - 方案 A（当前采用）：Python 异步生成器（`async def ... -> AsyncIterator[str]` + `yield`），直接交给 FastAPI `StreamingResponse`。
   - 方案 B：生产者协程向 `asyncio.Queue` 投递事件 + 消费者生成器拉取（多一层队列调度复杂度）。
4. 同步 ORM 与异步接口桥接：
   - 方案 A（当前采用）：在异步生成器里用 `starlette.concurrency.run_in_threadpool` 包装同步 SQLAlchemy 操作。
   - 方案 B：将整个数据库层迁移为 `sqlalchemy.ext.asyncio.AsyncSession` + 异步驱动（如 `aiosqlite` / `asyncpg`）。

【为什么要用这个方法】
1. 极度透明、零框架黑盒：手写几十行 Tool Calling 循环就能完整掌控流式分片拼接、工具与 `response_format` 切换、
   防幻觉校验与异常降级，非常适合学习 Agent 底层原理，也避免框架升级带来的隐性破坏。
2. 显著降低首字延迟（TTFT）与改善等待体感：
   - SSE 基于标准 HTTP，无需额外协议升级，天然穿透代理与网关；
   - 工具执行前先推 `status`（如“正在查询订单”），正文生成时逐片推 `delta`，让用户实时感知 Agent 进度。
3. 生产级健壮性设计：
   - 客户端刷新/点击停止时主动检测 `is_disconnected()` 止损省 Token；
   - `finally` 中通过 `CancelScope(shield=True)` 屏蔽取消信号，确保必定执行 `fail_turn` 清理并发锁并保存已推送的部分正文；
   - 同步数据库写入全部走线程池，不阻塞 FastAPI 主事件循环。
"""

import json
import re
from asyncio import CancelledError, Event
from collections.abc import AsyncIterator
from contextlib import aclosing
from typing import Literal
from uuid import uuid4

from anyio import CancelScope
from fastapi import Request
from langgraph.graph import END, START, StateGraph
from langgraph.store.base import BaseStore
from langgraph.types import Command, StreamWriter, interrupt
from openai import OpenAIError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..core.config import Settings
from ..models.conversation import ConversationTicketDraft
from ..models.user import User
from ..schemas.agent import (
    AgentContinueInput,
    AgentGraphState,
    AgentInput,
    AgentResult,
    AgentResumeInput,
    PrepareAfterSalesArgs,
    agentticketsInput,
    agentticketsResult,
)
from .agent import (
    MAX_AGENT_TURNS,
    MEMORY_TOOL_NAMES,
    ORDER_TOOL,
    STREAM_FORMAT_RULE,
    STREAM_SYSTEM_PROMPT,
    approve_tickets,
    execute_memory_tool,
    execute_order_tool,
    find_owned_order,
    lookup_orders,
)
from .agent_trace import AgentTrace
from .context_manager import (
    ContextBudgetExceededError,
    build_budgeted_model_messages,
    resolve_after_sales_order_in_context,
)
from .conversation_summary import (
    maybe_summarize_conversation_history,
    sanitize_paired_messages,
)
from .conversations import (
    ChatTurn,
    append_message,
    complete_turn,
    fail_turn,
    finalize_stopped_turn_in_db,
    pause_answer_turn,
    pause_turn,
    release_continue_lock_on_error,
    release_resume_lock,
)
from .json_stream import StreamAnswerParser
from .memory import (
    format_memories_for_prompt,
    is_user_memory_enabled,
    list_user_memories,
    upsert_user_memory,
    user_memory_namespace,
)
from .memory_extraction import analyze_user_directives, extract_memories_from_user_message
from .run_control import (
    ActiveRunController,
    RunControlInterrupted,
    await_with_control,
    register_run_controller,
    unregister_run_controller,
)
from .tickets import create_ticket


# 订单列表白名单
_ORDER_LIST_RE = re.compile(
    r"(?:帮我|请帮我|请)?(?:查询|查看|查一下|查下|看看|列出)?(?:一下)?(?:我的|全部|所有)?订单(?:列表|记录|有哪些|信息)?"
)

# 工单列表白名单（支持查工单列表/状态/进度，天然排除“提交工单/建单/转人工”）
_TICKET_LIST_RE = re.compile(
    r"(?:帮我|请帮我|请)?(?:查询|查看|查一下|查下|看看|列出)?(?:一下)?(?:我的|全部|所有)?工单(?:列表|记录|有哪些|状态|进度)?"
)

_TICKET_STATUS_LABELS = {"pending_review": "待审批", "approved": "已通过", "rejected": "已驳回"}


def sse(event: str, data: dict) -> str:
    """按 SSE（Server-Sent Events）文本协议格式拼装单条事件帧。

    【作用】
    将业务事件名（如 `conversation`、`status`、`delta`、`done`、`error`）与字典载荷序列化为标准 SSE 帧：
        event: <event>\n
        data: <json>\n\n

    【类似的方法 / 替代方案】
    - NDJSON（Newline-Delimited JSON，每行一个 JSON 对象，靠 `type` 字段区分事件）；
    - WebSocket 文本帧；
    - 仅发 `data: ...` 省略 `event:` 行（所有事件在前端都走默认 `message` 通道）。

    【为什么这么做】
    - SSE 规范强制以空行（两个换行符 `\\n\\n`）作为单条事件边界；缺少双换行会导致前端流式解析器一直缓冲等待而卡住。
    - 显式携带 `event:` 字段让前端能按事件类型清晰分流（区分“正文增量”“进度提示”“终态结构化结果”“错误告警”）。
    - 设置 `ensure_ascii=False` 让中文直接以 UTF-8 原文传输而非 `\\uXXXX` 转义，既减少约 2~3 倍流量体积，
      又方便在浏览器 DevTools Network 面板直接肉眼排查流式报文。
    """
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _history_visible_order_ids(messages: list[dict]) -> set[str]:
    """从当前会话的历史 `role="tool"` 消息中恢复已核实的真实订单 ID 白名单。

    【作用】
    扫描会话历史中的工具观察结果，提取其中 `orders` 列表里每条订单的 `id`，
    作为本轮 `visible_ids` 集合的初始值。

    【类似的方法 / 替代方案】
    - 方案 A（当前采用）：每次请求从会话历史消息（数据库持久化上下文）无状态重建白名单。
    - 方案 B：在后端进程内存或 Redis 中额外维护一份 `conversation_id -> visible_order_ids` 缓存。

    【为什么这么做】
    1. 防止多轮对话误杀合法引用：后端为了拦截模型幻觉编造订单 ID，要求模型输出的 `order_id` 必须落在 `visible_ids` 内。
       如果只在“本轮”调用 `lookup_orders` 时才收集 ID，那么当用户第 1 轮查完订单、第 2 轮直接说
       “帮我把这个订单转人工”时，模型直接沿用上文真实 `order_id` 而不重复查库，就会被误判为“未经核实的订单”。
    2. 无状态与数据一致：直接以已落库的 `tool` 消息为事实来源，无需额外存储状态，天然支持多实例水平扩展。
    """
    ids: set[str] = set()
    for item in messages:
        # 仅信任服务端写入的 tool 观察消息，绝不从 user 或 assistant 消息中提取订单 ID。
        if item.get("role") != "tool":
            continue
        try:
            data = json.loads(item.get("content") or "")
        except ValueError:
            continue
        if isinstance(data, dict) and isinstance(data.get("orders"), list):
            for order in data["orders"]:
                if isinstance(order, dict) and isinstance(order.get("id"), str):
                    ids.add(order["id"])
    return ids


def _is_ticket_query(message: str, messages: list[dict]) -> bool:
    """启发式判断本轮用户提问是否属于“工单查询”或针对上轮工单结果的追问。

    【作用】
    为 `StreamAnswerParser` 提供 `answering_tickets` 宽松解析开关的辅助判定，
    兼顾工单追问场景的容错性与转人工建单场景的准确性。

    【为什么这么做】
    1. 容错兜底：用户在第 2 轮追问“为什么被驳回”时，模型可能直接结合历史工单结果用纯文本回答而忘记包裹 JSON；
       若仅在“本轮刚调用过 `approve_tickets`”时才允许纯文本兜底，这类追问会在 JSON 解析阶段直接报错。
    2. 避免误伤建单意图：先显式排除“转人工 / 提交工单 / 建单”等关键词，
       确保真正需要返回 `route="transfer"` 触发前端建单入口的请求仍走严格 JSON 协议，不会被当成纯文本查询强行收口为 `route="answer"`。
    """
    text = message.strip()
    if any(word in text for word in ("转人工", "人工客服", "提交工单", "创建工单", "建单")):
        return False
    if "工单" in text:
        return True
    # 如果用户未显式提“工单”二字，但提到了审批/驳回/原因等追问词，则回溯最近一条 tool 消息：
    # 只要最近一次工具查询查的是 tickets，就认定本轮是对工单结果的延续追问。
    if any(word in text for word in ("驳回", "通过", "待审核", "待审批", "审批", "原因")):
        for item in reversed(messages):
            if item.get("role") == "tool":
                try:
                    data = json.loads(item.get("content") or "")
                except ValueError:
                    return False
                return isinstance(data, dict) and "tickets" in data
    return False


def is_order_ticket(message: str, messages: list[dict]):
    # 大模型挂了,判断数据是否在本地数据库,
    # 用户消息去空格
    # 判断用户提出的问题中是否包含这些文字,如果是那么就不能靠降级来回答用户问题
    text = message.strip().rstrip("。！!?？")
    if _ORDER_LIST_RE.fullmatch(text):
        return "order"
    if _TICKET_LIST_RE.fullmatch(text):
        return "ticket"
    return None


def _resolve_runtime_settings(request: Request) -> Settings:
    """兼容真实 `Settings` 实例与轻量单元测试中的 `SimpleNamespace` Mock 配置对象。"""
    raw = getattr(getattr(request, "app", None), "state", None)
    cfg = getattr(raw, "settings", None)
    if isinstance(cfg, Settings):
        return cfg
    return Settings(openai_model=getattr(cfg, "openai_model", "qwen-plus"))


def route_after_context(
    state: AgentGraphState,
) -> Literal["model", "pause_checkpoint", "__end__"]:
    """上下文构建节点后的条件路由：断线或停止直接终止；收到暂停信号则进入安全暂停点。"""
    if state.get("disconnected") or state.get("user_stopped"):
        return END
    if state.get("user_paused"):
        return "pause_checkpoint"
    return "model"


def route_after_model(state: AgentGraphState) -> Literal["tools", "__end__"]:
    """模型节点执行后的条件边路由（无暂停节点兼容模式）：决定进入工具节点还是直接结束状态图。"""
    if state.get("disconnected") or state.get("user_stopped"):
        return END
    if not state.get("tool_calls"):
        return END
    if state.get("rounds", 0) >= MAX_AGENT_TURNS:
        return END
    return "tools"


def route_after_model_with_pause(
    state: AgentGraphState,
) -> Literal["tools", "pause_checkpoint", "__end__"]:
    """模型节点执行后的条件边路由（支持用户主动暂停）：收到暂停进入 `pause_checkpoint` 持久化检查点。"""
    if state.get("disconnected") or state.get("user_stopped"):
        return END
    if state.get("user_paused"):
        return "pause_checkpoint"
    if not state.get("tool_calls"):
        return END
    if state.get("rounds", 0) >= MAX_AGENT_TURNS:
        return END
    return "tools"


def route_after_tools(state: AgentGraphState) -> Literal["model", "confirm_ticket", "__end__"]:
    """工具节点执行后的条件边路由（无独立上下文节点模式）：断线结束；售后草稿进人工确认；否则回模型。"""
    if state.get("disconnected") or state.get("user_stopped"):
        return END
    if state.get("pending_draft"):
        return "confirm_ticket"
    return "model"


def route_after_tools_with_context(
    state: AgentGraphState,
) -> Literal["build_context", "confirm_ticket", "pause_checkpoint", "__end__"]:
    """工具节点执行后的条件边路由（完整五阶段模式）：售后草稿优先展示真实确认卡片；用户暂停进入安全断点；否则回 `build_context` 重算预算。"""
    if state.get("disconnected") or state.get("user_stopped"):
        return END
    if state.get("pending_draft"):
        return "confirm_ticket"
    if state.get("user_paused"):
        return "pause_checkpoint"
    return "build_context"


def build_agent_graph(
    model_node,
    tool_node,
    confirm_ticket_node=None,
    checkpointer=None,
    *,
    load_memory_node=None,
    build_context_node=None,
    pause_checkpoint_node=None,
    store: BaseStore | None = None,
):
    """构建并编译支持记忆加载、Token 预算上下文构建、工具循环、用户暂停继续与 HITL 售后确认的 LangGraph 状态图。"""
    builder = StateGraph(AgentGraphState)
    builder.add_node("model", model_node)
    builder.add_node("tools", tool_node)

    use_memory_pipeline = load_memory_node is not None and build_context_node is not None
    if pause_checkpoint_node is not None:
        builder.add_node("pause_checkpoint", pause_checkpoint_node)
        builder.add_edge(
            "pause_checkpoint", "load_memory" if use_memory_pipeline else "model"
        )

    if use_memory_pipeline:
        builder.add_node("load_memory", load_memory_node)
        builder.add_node("build_context", build_context_node)
        builder.add_edge(START, "load_memory")
        builder.add_edge("load_memory", "build_context")
        ctx_map: dict = {"model": "model", END: END}
        if pause_checkpoint_node is not None:
            ctx_map["pause_checkpoint"] = "pause_checkpoint"
        builder.add_conditional_edges(
            "build_context",
            route_after_context,
            ctx_map,
        )
        next_after_tool_key = "build_context"
        after_tools_fn = route_after_tools_with_context
    else:
        builder.add_edge(START, "model")
        next_after_tool_key = "model"
        after_tools_fn = route_after_tools

    tools_mapping: dict = {next_after_tool_key: next_after_tool_key, END: END}
    if confirm_ticket_node is not None:
        builder.add_node("confirm_ticket", confirm_ticket_node)
        builder.add_edge("confirm_ticket", END)
        tools_mapping["confirm_ticket"] = "confirm_ticket"
    if pause_checkpoint_node is not None and use_memory_pipeline:
        tools_mapping["pause_checkpoint"] = "pause_checkpoint"

    model_mapping: dict = {"tools": "tools", END: END}
    if pause_checkpoint_node is not None:
        model_mapping["pause_checkpoint"] = "pause_checkpoint"
        builder.add_conditional_edges(
            "model",
            route_after_model_with_pause,
            model_mapping,
        )
    else:
        builder.add_conditional_edges(
            "model",
            route_after_model,
            model_mapping,
        )

    builder.add_conditional_edges(
        "tools",
        after_tools_fn,
        tools_mapping,
    )
    return builder.compile(checkpointer=checkpointer, store=store)


async def stream_agent_answer(
    payload: AgentInput,
    request: Request,
    session: Session,
    current_user: User,
    turn: ChatTurn | None = None,
) -> AsyncIterator[str]:
    """异步流式 Agent 主入口：编排多轮大模型推理与工具调用，并持续 `yield` SSE 事件字符串。

    【作用】
    驱动单次用户提问从“收到消息 ->（可选）多轮查工具 -> 增量输出回答 -> 持久化落库”的完整生命周期。
    当作为 FastAPI `StreamingResponse(..., media_type="text/event-stream")` 的内容源时，
    每一次 `yield` 都会立即刷新到 HTTP 响应流中，实时推送给浏览器。

    【推送的 SSE 事件协议一览】
    - `conversation`: `{"id": ..., "title": ...}` —— 会话元信息，开局立即下发，便于前端绑定会话。
    - `status`: `{"message": ...}` —— 阶段状态提示（如“正在处理你的问题”“正在查询订单”“正在检索知识库”）。
    - `delta`: `{"content": ...}` —— 经过 `StreamAnswerParser` 解包后的纯自然语言增量片段（打字机效果）。
    - `done`: `AgentResult` JSON —— 终态完整结构化结果（包含 `route`、`order_id`、`message` 等）。
    - `error`: `{"code": ..., "message": ...}` —— 分类降级后的用户可读错误事件。

    【核心流程】
    1. 准备消息列表 `messages` 与安全白名单 `visible_ids`；
    2. 追加本轮格式重申 `STREAM_FORMAT_RULE` 并下发 `conversation` 事件；
    3. 检查确定性“转人工”快捷口令，命中则直接短路完成；
    4. 进入 Agent 循环：
       a) 异步流式请求大模型（按 `answering_tickets` 动态互斥切换 `tools` 与 `response_format`）；
       b) 消费 chunk：检测断连、按 `part.index` 聚合 `tool_calls`、无工具调用时喂给 `StreamAnswerParser` 并推送 `delta`；
       c) 若本轮存在工具调用：校验完整度 -> 写 `assistant(tool_calls)` -> 逐个在线程池执行只读工具 -> 写 `tool` 结果 -> `continue` 下一轮；
       d) 若本轮无工具调用：调用 `answer.finish` 做终态强校验 -> `complete_turn` 落库 -> 推送 `done` -> `return`；
    5. 异常捕获分级降级推送 `error`，并在 `finally` 中通过 `CancelScope(shield=True)` 确保未完成回合释放会话锁并落库已输出片段。
    """
    # -------------------------------------------------------------------------
    # 步骤 1：构建推理上下文（支持持久化会话 turn 与无状态 payload.history 两种模式）
    # -------------------------------------------------------------------------
    messages = (
        turn.messages
        if turn is not None
        else [
            {"role": "system", "content": STREAM_SYSTEM_PROMPT},
            *[item.model_dump() for item in payload.history],
            {"role": "user", "content": payload.message},
        ]
    )
    # visible_ids：本会话中经后端工具核实过的真实订单 ID 白名单（包含历史轮次 + 本轮新查结果）。
    # 用于拦截模型幻觉或提示词注入编造的 order_id；不校验会导致前端转人工关联到不存在或他人的订单。
    visible_ids: set[str] = _history_visible_order_ids(messages)
    ticket_query = _is_ticket_query(payload.message, messages)
    # 备份追加 format_message 之前的历史消息（用于新会话携带客户端 history 或无 turn 测试模式）
    base_history_before_format = list(messages[1:-1]) if len(messages) >= 2 else []
    eff_settings = _resolve_runtime_settings(request)
    # partial_text：持续记录已经推给前端的增量正文文本。
    # 如果生成中途用户断连或上游报错，finally 块会把 partial_text 写入数据库，
    # 避免用户明明在屏幕上看到了半段回答、刷新页面后却凭空消失。
    partial_text = turn.prior_partial_text if (turn is not None and turn.is_continuing) else ""
    run_ctrl: ActiveRunController | None = None
    trace = AgentTrace(request, turn, "prepare_messages")
    trace.fields["model"] = eff_settings.openai_model
    try:
        is_continuing_run = bool(turn is not None and turn.is_continuing)
        if not is_continuing_run:
            # -----------------------------------------------------------------
            # 步骤 2：每轮动态注入格式重申指令，并第一时间下发会话与本轮运行标识
            # -----------------------------------------------------------------
            format_message = {"role": "system", "content": STREAM_FORMAT_RULE}
            messages.append(format_message)
            if turn is not None:
                trace.stage = "append_message"
                await run_in_threadpool(append_message, session, turn, format_message)

        if turn is not None:
            run_ctrl = register_run_controller(
                tenant_id=current_user.tenant_id,
                user_id=current_user.id,
                conversation_id=turn.conversation_id,
                request_id=turn.request_id,
                lock_id=turn.lock_id,
                pause_version=turn.pause_version,
            )
            # 开局首帧立即向前端提供 conversation_id 与本轮 request_id，确保首字出现前即可点击暂停或停止
            yield sse(
                "conversation",
                {
                    "id": turn.conversation_id,
                    "title": turn.title,
                    "request_id": turn.request_id,
                },
            )

        # ---------------------------------------------------------------------
        # 步骤 3：确定性规则短路（仅在新提问首跑时触发）
        # ---------------------------------------------------------------------
        if not is_continuing_run and payload.message.strip().rstrip("。！!?？") in {
            "人工",
            "转人工",
            "人工客服",
            "转人工客服",
        }:
            result = AgentResult(
                route="transfer",
                message="已为你转接人工客服，请点击下方入口提交申请。",
            )
            if turn is not None:
                trace.stage = "complete_turn"
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump(mode="json"))
            return

        delta_consumed = Event()
        checkpointer = (
            getattr(request.app.state, "checkpointer", None) if turn is not None else None
        )
        memory_store: BaseStore | None = getattr(request.app.state, "memory_store", None)
        if checkpointer is not None and turn is not None and not is_continuing_run:
            # 短期记忆与 Checkpointer 职责边界统一：
            # 普通新提问已通过 begin_turn 确认无未决售后草稿也无已暂停任务，清理旧终态快照；
            # 继续回答（is_continuing_run=True）则严禁清理，直接复用该线程暂停快照恢复执行！
            trace.stage = "checkpoint_reset"
            await checkpointer.adelete_thread(turn.conversation_id)

        needs_reset_partial = bool(is_continuing_run and turn is not None and turn.prior_partial_text)

        async def _reload_active_memories(
            store_inst: BaseStore | None, enabled: bool
        ) -> list[dict]:
            if not enabled:
                return []
            ns = user_memory_namespace(current_user.tenant_id, current_user.id)
            if store_inst is not None:
                found = await store_inst.asearch(
                    ns, limit=max(1, eff_settings.memory_max_items)
                )
                return [dict(item.value) for item in found]
            rows = await run_in_threadpool(
                list_user_memories,
                session,
                current_user,
                None,
                max(1, eff_settings.memory_max_items),
            )
            return [r.model_dump(mode="json") for r in rows]

        async def load_memory_node(
            state: AgentGraphState, *, store: BaseStore | None = None
        ) -> AgentGraphState:
            """LangGraph 记忆与意图预处理节点：解析本轮覆盖指令、安全提取并读取最新跨会话长期记忆、必要时触发增量摘要。"""
            if run_ctrl is not None and run_ctrl.stop_requested:
                return {"user_stopped": True}
            if run_ctrl is not None and run_ctrl.pause_requested:
                return {"user_paused": True, "partial_text": partial_text}
            if await request.is_disconnected():
                return {"disconnected": True}

            cur_msgs = list(state.get("messages") or messages)
            existing_in_flight = list(state.get("in_flight_messages") or [])
            skip_memory_extract = bool(is_continuing_run or existing_in_flight)
            history_already_loaded = bool(state.get("history_loaded"))

            directives_obj = analyze_user_directives(payload.message, cur_msgs[:-2])
            directives_dict = {
                "is_temporary": directives_obj.is_temporary,
                "has_long_term_save_intent": directives_obj.has_long_term_save_intent,
                "is_memory_delete_or_inspect": directives_obj.is_memory_delete_or_inspect,
                "has_sensitive_info": directives_obj.has_sensitive_info,
                "override_order_all": directives_obj.override_order_all,
                "override_ticket_all": directives_obj.override_ticket_all,
                "explicit_order_status": directives_obj.explicit_order_status,
                "explicit_ticket_status": directives_obj.explicit_ticket_status,
                "confirmed_clear_all": directives_obj.confirmed_clear_all,
            }

            trace.stage = "memory_load"
            mem_enabled = False
            try:
                mem_enabled = await run_in_threadpool(
                    is_user_memory_enabled, session, current_user, eff_settings
                )
            except Exception as exc:
                trace.report("memory_setting_load_fallback", exc)
                trace.reported = False

            active_store = store or memory_store
            # 仅在新提问首次进入时执行自动提取保存；暂停恢复继续时跳过提取，防止已删除的偏好被原问题二次重提取写入！
            if mem_enabled and not skip_memory_extract:
                trace.stage = "memory_extract"
                try:
                    extracted = extract_memories_from_user_message(payload.message)
                    if extracted:
                        trace.stage = "memory_save"
                        ns = user_memory_namespace(current_user.tenant_id, current_user.id)
                        conv_id = turn.conversation_id if turn is not None else None
                        for mem_item in extracted:
                            if active_store is not None:
                                await active_store.aput(
                                    ns,
                                    mem_item["memory_key"],
                                    {**mem_item, "source_conversation_id": conv_id},
                                )
                            else:
                                await run_in_threadpool(
                                    upsert_user_memory,
                                    session,
                                    current_user,
                                    mem_item["memory_key"],
                                    mem_item["memory_value"],
                                    memory_type=mem_item["memory_type"],
                                    source="user_message",
                                    source_conversation_id=conv_id,
                                )
                except Exception as exc:
                    trace.report("memory_save_fallback", exc)
                    trace.reported = False

            # 无论是新提问还是暂停后继续回答，都从实时数据库重读最新记忆开关与偏好版本，严禁重新注入暂停期间已删除的记忆
            loaded_memories: list[dict] = []
            if mem_enabled:
                trace.stage = "memory_load"
                try:
                    loaded_memories = await _reload_active_memories(active_store, True)
                except Exception as exc:
                    trace.report("memory_load_fallback", exc)
                    trace.reported = False

            summary_data: dict | None = state.get("summary_data")
            summary_last_id = int(state.get("summary_last_message_id") or 0)
            recent_units_msgs: list[list[dict]] = list(state.get("recent_turn_units") or [])

            if not history_already_loaded:
                if turn is not None and turn.history_records:
                    mem_prompt_preview = format_memories_for_prompt(
                        loaded_memories, max_items=eff_settings.memory_max_items
                    )
                    (
                        summary_data,
                        summary_last_id,
                        kept_units,
                        did_summarize,
                    ) = await maybe_summarize_conversation_history(
                        session=session,
                        current_user=current_user,
                        conversation_id=turn.conversation_id,
                        history_records=turn.history_records,
                        system_prompt=STREAM_SYSTEM_PROMPT,
                        format_rule=STREAM_FORMAT_RULE,
                        user_message=payload.message,
                        memory_prompt=mem_prompt_preview,
                        tools_schema=None if ticket_query else ORDER_TOOL,  # type: ignore[arg-type]
                        settings=eff_settings,
                        llm_client=getattr(request.app.state, "llm_client", None),
                        trace=trace,
                        has_pending_draft=bool(state.get("pending_draft")),
                    )
                    recent_units_msgs = [u.messages for u in kept_units]
                    if did_summarize:
                        trace.fields["summarized"] = True
                elif base_history_before_format:
                    cleaned_client = sanitize_paired_messages(base_history_before_format)
                    if cleaned_client:
                        recent_units_msgs = [cleaned_client]

            if run_ctrl is not None and run_ctrl.stop_requested:
                return {"user_stopped": True}
            if run_ctrl is not None and run_ctrl.pause_requested:
                return {
                    "history_loaded": True,
                    "memory_enabled": mem_enabled,
                    "active_memories": loaded_memories,
                    "turn_directives": directives_dict,
                    "summary_data": summary_data,
                    "summary_last_message_id": summary_last_id,
                    "recent_turn_units": recent_units_msgs,
                    "in_flight_messages": existing_in_flight,
                    "user_paused": True,
                    "partial_text": partial_text,
                }

            return {
                "history_loaded": True,
                "memory_enabled": mem_enabled,
                "active_memories": loaded_memories,
                "turn_directives": directives_dict,
                "summary_data": summary_data,
                "summary_last_message_id": summary_last_id,
                "recent_turn_units": recent_units_msgs,
                "in_flight_messages": existing_in_flight,
                "user_paused": False,
                "user_stopped": False,
            }

        async def build_context_node(state: AgentGraphState) -> AgentGraphState:
            """LangGraph 上下文预算与裁剪节点：每次调用大模型前统一核算 Token 预算并按 6 级优先级组装消息。"""
            if run_ctrl is not None and run_ctrl.stop_requested:
                return {"user_stopped": True}
            if run_ctrl is not None and run_ctrl.pause_requested:
                return {"user_paused": True, "partial_text": partial_text}
            if await request.is_disconnected():
                return {"disconnected": True}

            answering_tickets = state.get("answering_tickets", False)
            tools_for_budget = None if answering_tickets else ORDER_TOOL

            trace.stage = "token_estimate"
            ctx = build_budgeted_model_messages(
                system_prompt=STREAM_SYSTEM_PROMPT,
                format_rule=STREAM_FORMAT_RULE,
                current_user_message=payload.message,
                recent_turn_units=list(state.get("recent_turn_units") or []),
                in_flight_round_messages=list(state.get("in_flight_messages") or []),
                active_memories=list(state.get("active_memories") or []),
                memory_enabled=bool(state.get("memory_enabled", False)),
                summary_data=state.get("summary_data"),
                tools_schema=tools_for_budget,  # type: ignore[arg-type]
                settings=eff_settings,
            )
            if ctx.budget_report.get("trim_count", 0) > 0:
                trace.stage = "context_trim"
            else:
                trace.stage = "context_build"
            trace.fields["tokens_before_trim"] = ctx.budget_report["tokens_before_trim"]
            trace.fields["tokens_after_trim"] = ctx.budget_report["tokens_after_trim"]
            trace.fields["trim_count"] = ctx.budget_report["trim_count"]
            return {
                "prepared_messages": ctx.messages,
                "context_budget": ctx.budget_report,
            }

        async def model_node(state: AgentGraphState, writer: StreamWriter) -> AgentGraphState:
            """LangGraph 模型推理节点：支持思考期/首字前与流式输出期即时响应暂停/停止控制信号，主动关闭上游连接。"""
            nonlocal partial_text, needs_reset_partial
            prev_rounds = int(state.get("rounds", 0))
            rounds = prev_rounds + 1
            answering_tickets = state.get("answering_tickets", False)
            cur_messages = list(
                state.get("prepared_messages") or state.get("messages") or messages
            )
            cur_visible = set(state.get("visible_ids") or visible_ids)
            trace.fields.update(round=rounds, finish_reason=None, raw_chars=0, text_chars=0)

            if run_ctrl is not None and run_ctrl.stop_requested:
                return {"user_stopped": True, "partial_text": partial_text}
            if run_ctrl is not None and run_ctrl.pause_requested:
                return {"rounds": prev_rounds, "user_paused": True, "partial_text": partial_text, "tool_calls": []}

            if needs_reset_partial:
                writer(sse("status", {"message": "正在重新生成本段回答"}))
                writer(sse("reset_delta", {"message": "正在重新生成本段回答"}))
                partial_text = ""
                needs_reset_partial = False
            else:
                writer(sse("status", {"message": "正在处理你得问题"}))

            trace.stage = "model_request"
            calls: dict[int, dict] = {}
            answer = StreamAnswerParser(cur_visible, answering_tickets or ticket_query)
            finish_reason = None
            stream = None
            try:
                stream = await await_with_control(
                    request.app.state.llm_client.chat.completions.create(
                        model=eff_settings.openai_model,
                        messages=cur_messages,
                        **(
                            {"response_format": {"type": "json_object"}}
                            if answering_tickets
                            else {"tools": ORDER_TOOL, "tool_choice": "auto"}
                        ),
                        stream=True,
                    ),
                    run_ctrl,
                )
                trace.stage = "model_stream"
                async with stream:
                    stream_iter = stream.__aiter__()
                    while True:
                        try:
                            chunk = await await_with_control(stream_iter.__anext__(), run_ctrl)
                        except StopAsyncIteration:
                            break
                        if await request.is_disconnected():
                            if run_ctrl is not None and run_ctrl.pause_requested:
                                raise RunControlInterrupted("pause")
                            if run_ctrl is not None and run_ctrl.stop_requested:
                                raise RunControlInterrupted("stop")
                            return {"rounds": rounds, "disconnected": True}
                        if not chunk.choices:
                            continue
                        finish_reason = chunk.choices[0].finish_reason or finish_reason
                        trace.fields["finish_reason"] = finish_reason
                        delta = chunk.choices[0].delta
                        for part in delta.tool_calls or []:
                            call = calls.setdefault(
                                part.index,
                                {
                                    "id": "",
                                    "type": "function",
                                    "function": {"name": "", "arguments": ""},
                                },
                            )
                            if part.id:
                                call["id"] = part.id
                            if part.function:
                                call["function"]["name"] += part.function.name or ""
                                call["function"]["arguments"] += part.function.arguments or ""
                        if delta.content and not calls:
                            trace.stage = "answer_feed"
                            fragment = answer.feed(delta.content)
                            partial_text = answer.text
                            if fragment:
                                trace.stage = "delta_delivery"
                                delta_consumed.clear()
                                writer(sse("delta", {"content": fragment}))
                                await await_with_control(delta_consumed.wait(), run_ctrl)
                        trace.stage = "model_stream"
                if calls:
                    trace.stage = "tool_validation"
                    if finish_reason not in {"tool_calls", "stop"}:
                        raise ValueError("工具参数未完整返回")
                    if answer.has_answer:
                        raise ValueError("模型同时输出了答案与工具调用")
                    return {
                        "rounds": rounds,
                        "tool_calls": [calls[index] for index in sorted(calls)],
                    }
                trace.stage = "answer_finish"
                return {"rounds": rounds, "tool_calls": [], "result": answer.finish(finish_reason)}
            except RunControlInterrupted as sig:
                # 主动丢弃任何未完整收齐的半截 tool_calls 参数，async with stream 已自动关闭上游连接
                if sig.action == "stop":
                    return {"user_stopped": True, "partial_text": partial_text, "tool_calls": []}
                return {
                    "rounds": prev_rounds,
                    "user_paused": True,
                    "partial_text": partial_text,
                    "tool_calls": [],
                }
            finally:
                trace.fields.update(raw_chars=len(answer.raw_output), text_chars=len(answer.text))

        async def tool_node(
            state: AgentGraphState,
            writer: StreamWriter,
            *,
            store: BaseStore | None = None,
        ) -> AgentGraphState:
            """LangGraph 工具执行节点：在不可中断工具的安全边界检查暂停/停止信号，严格保证已落盘工具配对完整性。"""
            trace.stage = "tool_node"
            if run_ctrl is not None and run_ctrl.stop_requested:
                return {"user_stopped": True, "tool_calls": []}
            if run_ctrl is not None and run_ctrl.pause_requested:
                prev_r = max(0, int(state.get("rounds", 1)) - 1)
                return {
                    "rounds": prev_r,
                    "user_paused": True,
                    "partial_text": partial_text,
                    "tool_calls": [],
                }
            if await request.is_disconnected():
                return {"disconnected": True}
            tool_calls = state.get("tool_calls", [])
            answering_tickets = state.get("answering_tickets", False)
            cur_messages = list(state.get("messages") or messages)
            in_flight = list(state.get("in_flight_messages") or [])
            cur_visible = set(state.get("visible_ids") or visible_ids)
            mem_enabled = bool(state.get("memory_enabled", False))
            cur_active_memories = list(state.get("active_memories") or [])
            turn_directives = dict(state.get("turn_directives") or {})
            prepared_draft: dict | None = None

            executed_calls: list[dict] = []
            executed_tool_msgs: list[dict] = []

            for call in tool_calls:
                if run_ctrl is not None and (run_ctrl.stop_requested or run_ctrl.pause_requested):
                    break
                if await request.is_disconnected():
                    return {"disconnected": True}
                tool_name = call["function"]["name"]
                trace.stage = "tool_prepare"
                trace.fields["last_tool"] = (
                    tool_name if any(t["function"]["name"] == tool_name for t in ORDER_TOOL)
                    else "unknown"
                )

                if tool_name == "prepare_after_sales_ticket":
                    if prepared_draft is not None:
                        obs = json.dumps(
                            {"error": "单次仅支持确认一份售后申请草稿"}, ensure_ascii=False
                        )
                        executed_calls.append(call)
                        executed_tool_msgs.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        continue
                    try:
                        args = PrepareAfterSalesArgs.model_validate_json(
                            call["function"]["arguments"]
                        )
                    except ValueError:
                        obs = json.dumps({"error": "售后申请草稿参数无效"}, ensure_ascii=False)
                        executed_calls.append(call)
                        executed_tool_msgs.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        continue

                    writer(sse("status", {"message": "正在核实订单并生成售后草稿"}))
                    trace.stage = "order_check"
                    probe_msgs = [*cur_messages, {"role": "assistant", "tool_calls": [call]}]
                    order_row, clarify_err = await run_in_threadpool(
                        resolve_after_sales_order_in_context,
                        session,
                        current_user,
                        args.order_ref,
                        payload.message,
                        probe_msgs,
                        find_owned_order,
                    )
                    if order_row is None:
                        obs = json.dumps(
                            clarify_err
                            or {"error": "订单不存在或无权访问，请先与用户核实正确的本人订单号"},
                            ensure_ascii=False,
                        )
                        executed_calls.append(call)
                        executed_tool_msgs.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        continue

                    cur_visible.add(order_row.id)
                    draft_id = uuid4().hex
                    executed_calls.append(call)
                    prepared_draft = {
                        "draft_id": draft_id,
                        "request_id": state.get("request_id") or (turn.request_id if turn else ""),
                        "order_id": order_row.id,
                        "order_no": order_row.order,
                        "question": args.question,
                        "tool_call_id": call["id"],
                        "idempotency_key": f"hitl-{draft_id}",
                    }
                    break

                if tool_name in MEMORY_TOOL_NAMES:
                    writer(
                        sse(
                            "status",
                            {
                                "message": {
                                    "save_user_memory": "正在保存你的偏好记忆",
                                    "search_user_memories": "正在查询你的长期记忆",
                                    "update_user_memory": "正在更新你的偏好记忆",
                                    "delete_user_memory": "正在管理你的长期记忆",
                                }.get(tool_name, "正在处理记忆")
                            },
                        )
                    )
                    trace.stage = {
                        "save_user_memory": "memory_save",
                        "search_user_memories": "memory_load",
                        "update_user_memory": "memory_update",
                        "delete_user_memory": "memory_delete",
                    }.get(tool_name, "memory_save")
                    try:
                        observation = await run_in_threadpool(
                            execute_memory_tool,
                            tool_name,
                            call["function"]["arguments"],
                            session,
                            current_user,
                            user_message=payload.message,
                            conversation_id=turn.conversation_id if turn is not None else None,
                            memory_enabled=mem_enabled,
                            turn_directives=turn_directives,
                        )
                        if mem_enabled and tool_name != "search_user_memories":
                            cur_active_memories = await _reload_active_memories(
                                store or memory_store, True
                            )
                    except Exception as exc:
                        trace.report("memory_tool_fallback", exc)
                        trace.reported = False
                        observation = json.dumps(
                            {"error": "记忆服务暂时不可用，已跳过记忆操作"}, ensure_ascii=False
                        )
                    executed_calls.append(call)
                    executed_tool_msgs.append(
                        {"role": "tool", "tool_call_id": call["id"], "content": observation}
                    )
                    continue

                writer(
                    sse(
                        "status",
                        {
                            "message": {
                                "approve_tickets": "正在查询工单",
                                "lookup_orders": "正在查询订单",
                                "search_knowledgeArgs": "正在检索知识库",
                                "search_order_summaryArgs": "正在统计订单数据",
                                "search_ticket_summaryArgs": "正在统计工单数据",
                            }.get(tool_name, "正在查询")
                        },
                    )
                )
                trace.stage = "tool_execute"
                observation, ids = await run_in_threadpool(
                    execute_order_tool,
                    tool_name,
                    call["function"]["arguments"],
                    session,
                    current_user,
                    eff_settings,
                    active_memories=cur_active_memories if mem_enabled else None,
                    turn_directives=turn_directives,
                )
                cur_visible.update(ids)
                tool_result = json.loads(observation)
                if tool_name == "approve_tickets" and "tickets" in tool_result:
                    answering_tickets = True
                if tool_name == "search_ticket_summaryArgs" and "total_count" in tool_result:
                    answering_tickets = True
                executed_calls.append(call)
                executed_tool_msgs.append(
                    {"role": "tool", "tool_call_id": call["id"], "content": observation}
                )

            if executed_calls:
                assistant_call_msg = {"role": "assistant", "tool_calls": executed_calls}
                cur_messages.append(assistant_call_msg)
                in_flight.append(assistant_call_msg)
                if turn is not None:
                    trace.stage = "append_message"
                    await run_in_threadpool(append_message, session, turn, assistant_call_msg)
                for t_msg in executed_tool_msgs:
                    cur_messages.append(t_msg)
                    in_flight.append(t_msg)
                    if turn is not None:
                        trace.stage = "append_message"
                        await run_in_threadpool(append_message, session, turn, t_msg)

            paused_at_boundary = bool(
                prepared_draft is None
                and run_ctrl is not None
                and run_ctrl.pause_requested
                and not run_ctrl.stop_requested
            )
            stopped_at_boundary = bool(
                prepared_draft is None and run_ctrl is not None and run_ctrl.stop_requested
            )
            next_rounds = (
                int(state.get("rounds", 1))
                if executed_calls
                else max(0, int(state.get("rounds", 1)) - 1)
            )
            return {
                "rounds": next_rounds,
                "messages": cur_messages,
                "in_flight_messages": in_flight,
                "active_memories": cur_active_memories,
                "visible_ids": sorted(cur_visible),
                "tool_calls": [],
                "answering_tickets": answering_tickets,
                "pending_draft": prepared_draft,
                "user_paused": paused_at_boundary,
                "user_stopped": stopped_at_boundary,
                "partial_text": partial_text,
            }

        async def pause_checkpoint_node(state: AgentGraphState) -> AgentGraphState:
            """用户主动暂停安全检查点节点：调用 LangGraph `interrupt()` 持久化已完成步骤与上下文，与售后 `confirm_ticket` 彻底隔离。"""
            trace.stage = "user_pause_checkpoint"
            resume_signal = interrupt(
                {
                    "kind": "user_pause",
                    "request_id": state.get("request_id") or (turn.request_id if turn else ""),
                    "partial_text": state.get("partial_text") or partial_text,
                    "rounds": int(state.get("rounds") or 0),
                }
            )
            if not isinstance(resume_signal, dict) or resume_signal.get("action") != "continue":
                raise ValueError("无效的继续回答恢复指令")
            return {
                "user_paused": False,
                "user_stopped": False,
            }

        async def confirm_ticket_node(
            state: AgentGraphState, writer: StreamWriter
        ) -> AgentGraphState:
            """独立人工确认节点：调用 `interrupt()` 暂停；恢复后核验草稿与本人订单归属并执行建单或取消。"""
            trace.stage = "confirm_ticket"
            draft = state.get("pending_draft")
            if not isinstance(draft, dict) or not draft.get("draft_id"):
                raise ValueError("缺少有效的待确认售后草稿")

            decision = interrupt(
                {
                    "draft_id": draft["draft_id"],
                    "order_id": draft["order_id"],
                    "order_no": draft["order_no"],
                    "question": draft["question"],
                }
            )
            if not isinstance(decision, dict):
                raise ValueError("无效的断点恢复指令")
            if (
                decision.get("draft_id") != draft["draft_id"]
                or decision.get("request_id") != draft.get("request_id")
            ):
                raise ValueError("恢复指令与当前挂起草稿不匹配")

            cur_messages = list(state.get("messages") or [])
            action = decision.get("action")
            if action == "cancel":
                writer(sse("status", {"message": "正在取消售后申请"}))
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": draft["tool_call_id"],
                    "content": json.dumps(
                        {"status": "cancelled", "message": "用户已取消售后申请"},
                        ensure_ascii=False,
                    ),
                }
                cur_messages.append(tool_msg)
                return {
                    "messages": cur_messages,
                    "pending_draft": None,
                    "result": AgentResult(
                        route="answer",
                        order_id=draft["order_id"],
                        message="已取消，未提交售后申请",
                    ),
                }

            if action == "confirm":
                writer(sse("status", {"message": "正在提交售后工单"}))
                trace.stage = "order_check"
                owned = await run_in_threadpool(
                    find_owned_order, session, current_user, draft["order_id"]
                )
                if owned is None:
                    raise PermissionError("订单不存在或无权访问")
                final_question = str(decision.get("question") or draft["question"]).strip()
                trace.stage = "create_ticket"
                ticket = await run_in_threadpool(
                    create_ticket,
                    session,
                    current_user,
                    agentticketsInput(order_id=draft["order_id"], question=final_question),
                    draft["idempotency_key"],
                )
                ticket_view = agentticketsResult.model_validate(ticket)
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": draft["tool_call_id"],
                    "content": json.dumps(
                        {
                            "status": "created",
                            "ticket_code": ticket.code,
                            "ticket_id": ticket.id,
                            "order_no": draft["order_no"],
                            "question": ticket.question,
                        },
                        ensure_ascii=False,
                    ),
                }
                cur_messages.append(tool_msg)
                return {
                    "messages": cur_messages,
                    "pending_draft": None,
                    "result": AgentResult(
                        route="answer",
                        order_id=draft["order_id"],
                        message=(
                            f"已为你提交订单 {draft['order_no']} 的售后申请"
                            f"（工单编号：{ticket.code}），可在下方查看处理进度。"
                        ),
                        ticket=ticket_view,
                    ),
                }

            raise ValueError("不支持的确认动作")

        trace.stage = "graph_build"
        agent_graph = build_agent_graph(
            model_node,
            tool_node,
            confirm_ticket_node=confirm_ticket_node,
            checkpointer=checkpointer,
            load_memory_node=load_memory_node,
            build_context_node=build_context_node,
            pause_checkpoint_node=pause_checkpoint_node,
            store=memory_store,
        )
        graph_config: dict = {"recursion_limit": MAX_AGENT_TURNS * 4 + 12}
        if checkpointer is not None and turn is not None:
            graph_config["configurable"] = {"thread_id": turn.conversation_id}

        graph_input: AgentGraphState | Command
        if is_continuing_run and turn is not None:
            graph_input = Command(
                resume={
                    "action": "continue",
                    "request_id": turn.request_id,
                    "pause_version": turn.pause_version,
                }
            )
        else:
            graph_input = {
                "rounds": 0,
                "request_id": turn.request_id if turn is not None else "",
                "messages": list(messages),
                "visible_ids": sorted(visible_ids),
                "tool_calls": [],
                "answering_tickets": False,
                "pending_draft": None,
                "result": None,
                "disconnected": False,
                "user_paused": False,
                "user_stopped": False,
                "partial_text": "",
            }

        final_state: AgentGraphState = {}
        saw_interrupt = False
        trace.stage = "graph_run"
        async with aclosing(
            agent_graph.astream(
                graph_input,
                config=graph_config,
                stream_mode=["custom", "values"],
            )
        ) as graph_stream:
            async for mode, data in graph_stream:
                if mode == "custom":
                    yield data
                    if data.startswith("event: delta\n"):
                        delta_consumed.set()
                else:
                    if isinstance(data, dict) and "__interrupt__" in data:
                        saw_interrupt = True
                    final_state = data

        # 1. 优先识别售后草稿人工确认中断（若工具刚进入人工确认流程，展示真实售后确认卡片）
        if saw_interrupt and turn is not None and checkpointer is not None:
            trace.stage = "checkpoint_read"
            snap = await agent_graph.aget_state(graph_config)
            paused_draft = snap.values.get("pending_draft") if snap and snap.values else None
            if (
                snap
                and "confirm_ticket" in (snap.next or ())
                and isinstance(paused_draft, dict)
                and paused_draft.get("request_id") == turn.request_id
            ):
                trace.stage = "pause_turn"
                public_draft = await run_in_threadpool(
                    pause_turn, session, current_user, turn, paused_draft
                )
                yield sse(
                    "approval_required",
                    {
                        "conversation_id": turn.conversation_id,
                        "title": turn.title,
                        "draft": public_draft,
                    },
                )
                return

            # 2. 识别用户主动回答暂停安全检查点：落盘 PAUSED 状态并释放锁与当前 SSE 连接
            if (
                snap
                and "pause_checkpoint" in (snap.next or ())
                and snap.values.get("request_id") == turn.request_id
            ):
                trace.stage = "user_pause_save"
                completed_r = int(snap.values.get("rounds") or 0)
                paused_view = await run_in_threadpool(
                    pause_answer_turn,
                    session,
                    current_user,
                    turn,
                    partial_text,
                    completed_r,
                )
                yield sse(
                    "paused",
                    {
                        "conversation_id": turn.conversation_id,
                        "title": turn.title,
                        **paused_view.model_dump(mode="json"),
                    },
                )
                return

        # 3. 识别用户主动点击“停止回答”：保留已有文字标为已停止，清理快照与会话锁，不下发错误提示
        if turn is not None and (
            final_state.get("user_stopped")
            or (run_ctrl is not None and run_ctrl.stop_requested)
        ):
            trace.stage = "user_stop_finalize"
            stopped_text = await run_in_threadpool(
                finalize_stopped_turn_in_db,
                session,
                current_user,
                turn.conversation_id,
                turn.request_id,
                partial_text,
                turn.lock_id,
            )
            turn.finished = True
            if checkpointer is not None:
                await checkpointer.adelete_thread(turn.conversation_id)
            yield sse(
                "stopped",
                {
                    "conversation_id": turn.conversation_id,
                    "title": turn.title,
                    "request_id": turn.request_id,
                    "partial_text": stopped_text,
                },
            )
            return

        if final_state.get("disconnected"):
            trace.report("client_disconnected")
            return

        trace.stage = "graph_result"
        result = final_state.get("result")
        if result is None or (
            turn is not None and final_state.get("request_id") != turn.request_id
        ):
            raise ValueError("问答模型未在限定轮次内完成回答")

        if turn is not None:
            trace.stage = "complete_turn"
            in_flight_tools = [
                m
                for m in (final_state.get("in_flight_messages") or [])
                if isinstance(m, dict) and m.get("role") == "tool"
            ]
            result = await run_in_threadpool(
                complete_turn, session, turn, result, in_flight_tools
            )
            if checkpointer is not None:
                await checkpointer.adelete_thread(turn.conversation_id)
        yield sse("done", result.model_dump(mode="json"))
        return

    # -------------------------------------------------------------------------
    # 步骤 5：分层异常捕获与 SSE 优雅降级
    # -------------------------------------------------------------------------
    # 为什么在生成器内部捕获异常并 `yield sse("error", ...)`，而不是直接把异常抛给 FastAPI：
    # - 一旦 HTTP 200 的 SSE 流已经开始下发（例如已经发过 `conversation` / `status`），HTTP 状态码无法再改成 500/502；
    # - 直接抛异常只会让底层 TCP 连接突然断开，前端看不到明确原因；
    # SSE 协议保持不变，后端按请求记录脱敏诊断。
    except OpenAIError as exc:
        trace.report("model_request_failed", exc)
        vaildateanswer = is_order_ticket(payload.message, messages)
        if not partial_text and vaildateanswer is not None:
            try:
                # 同步查库放进线程池，避免阻塞 FastAPI 异步事件循环
                trace.stage = "fallback_query"
                fallback_text = await run_in_threadpool(
                    fallback_message, vaildateanswer, session, current_user
                )
                result = AgentResult(route="answer", order_id=None, message=fallback_text)
                if turn is not None:
                    # 必须落库并把 turn.finished 置为 True，否则 finally 会误标成 interrupted
                    trace.stage = "complete_turn"
                    result = await run_in_threadpool(complete_turn, session, turn, result)
                yield sse("delta", {"content": result.message})
                yield sse("done", result.model_dump(mode="json"))
                return
            except Exception as exc:
                trace.report("fallback_failed", exc)
        yield sse("error", {"code": 502, "message": "问答模型暂时不可用，请重试"})
    except ContextBudgetExceededError as exc:
        trace.stage = "context_trim"
        trace.report("context_budget_exceeded", exc)
        yield sse("error", {"code": 400, "message": str(exc)})
    except ValueError as exc:
        trace.report("validation_failed", exc)
        yield sse("error", {"code": 502, "message": "未能获得完整有效的回答，请重试"})
    except Exception as exc:
        trace.report("answer_failed", exc)
        yield sse("error", {"code": 500, "message": "问答服务发生错误，请重试"})

    # -------------------------------------------------------------------------
    # 步骤 6：不可打断的终态清理与防锁泄漏兜底（finally + CancelScope Shield）
    # -------------------------------------------------------------------------
    except (CancelledError, GeneratorExit):
        if not trace.reported and not (turn and turn.finished):
            trace.report("stream_cancelled")
        raise
    finally:
        unregister_run_controller(run_ctrl)
        if turn is not None and not turn.finished:
            with CancelScope(shield=True):
                try:
                    if turn.is_continuing and not (
                        run_ctrl is not None and run_ctrl.stop_requested
                    ):
                        await run_in_threadpool(
                            release_continue_lock_on_error, session, turn
                        )
                    else:
                        await run_in_threadpool(
                            fail_turn,
                            session,
                            turn,
                            partial_text,
                            "回答中断或生成失败",
                            "interrupted",
                        )
                except Exception as exc:
                    trace.report("cleanup_failed", exc)
                    raise


async def stream_agent_continue(
    payload: AgentContinueInput,
    request: Request,
    session: Session,
    current_user: User,
    turn: ChatTurn,
) -> AsyncIterator[str]:
    """从已确认的 `pause_checkpoint` 检查点恢复继续生成回答，复用原用户问题与已完成工具结果，绝不重复写入用户消息。"""
    synthetic_input = AgentInput(
        message=turn.question or "继续回答",
        conversation_id=payload.conversation_id,
    )
    async for frame in stream_agent_answer(
        synthetic_input,
        request,
        session,
        current_user,
        turn,
    ):
        yield frame


def fallback_message(kind: str, session: Session, current_user: User) -> str:
    # 判断用户提出的是走订单的方法还是工单的方法
    if kind == "order":
        # 调用订单方法
        raw_json, _ = lookup_orders(session, current_user, None)
        # 格式化数据
        data = json.loads(raw_json)
        # 查看数据是否有orders订单,如果没有就返回空数组
        orders = data.get("orders", [])
        if not orders:
            return "问答模型不可用,已为你查询数据库,当前暂无订单记录"
        lines = [
            f"- {item['order_no']}｜{item['status_label']}｜金额:{item['amount']}"
            for item in orders
        ]
        if data.get("truncated"):
            lines.append("仅展示前10条订单")
        return "问答模型不可用，已为你直接查询到以下订单：\n" + "\n".join(lines)
    if kind == "ticket":
        raw_json, _ = approve_tickets(session, current_user, None)
        # 格式化数据
        data = json.loads(raw_json)
        # 查看数据是否有orders订单,如果没有就返回空数组
        tickets = data.get("tickets", [])
        if not tickets:
            return "问答模型不可用,已为你查询数据库,当前暂无工单记录"
        lines = [
            f"- {item['code']} |{_TICKET_STATUS_LABELS.get(item['status'], item['status'])} | {item['question']}"
            for item in tickets
        ]
        if data.get("truncated"):
            lines.append("仅展示前10条工单")
        return "问答模型暂时不可用，已为你直接查询到以下工单：\n" + "\n".join(lines)
    raise ValueError(f"不支持的降级查询类型:{kind}")


async def stream_agent_resume(
    payload: AgentResumeInput,
    request: Request,
    session: Session,
    current_user: User,
    turn: ChatTurn,
) -> AsyncIterator[str]:
    """从同一 `thread_id` 的 LangGraph 检查点恢复执行人工确认或取消决策，并流式推送终态结果。"""
    trace = AgentTrace(request, turn, "resume_load")
    try:
        yield sse("conversation", {"id": turn.conversation_id, "title": turn.title})
        checkpointer = getattr(request.app.state, "checkpointer", None)
        draft_row = await run_in_threadpool(
            session.get, ConversationTicketDraft, turn.draft_id
        )
        if draft_row is None:
            raise ValueError("找不到待恢复的售后决策记录")

        # 特殊安全补偿分支：检查点已核实丢失、尚未建单且用户明确请求取消 -> 不调用 Command，直接安全完成取消收尾
        if turn.missing_checkpoint_cancel:
            yield sse("status", {"message": "正在安全取消售后申请"})
            tool_msg = {
                "role": "tool",
                "tool_call_id": draft_row.tool_call_id,
                "content": json.dumps(
                    {"status": "cancelled", "message": "用户已取消售后申请"},
                    ensure_ascii=False,
                ),
            }
            result = AgentResult(
                route="answer",
                order_id=draft_row.order_id,
                message="已取消，未提交售后申请",
            )
            trace.stage = "complete_turn"
            result = await run_in_threadpool(
                complete_turn, session, turn, result, [tool_msg]
            )
            yield sse("delta", {"content": result.message})
            yield sse("done", result.model_dump(mode="json"))
            return

        async def _unused_node(state: AgentGraphState) -> AgentGraphState:
            return state

        async def confirm_ticket_node(
            state: AgentGraphState, writer: StreamWriter
        ) -> AgentGraphState:
            draft = state.get("pending_draft")
            trace.stage = "confirm_ticket"
            if not isinstance(draft, dict) or not draft.get("draft_id"):
                raise ValueError("缺少有效的待确认售后草稿")

            decision = interrupt(
                {
                    "draft_id": draft["draft_id"],
                    "order_id": draft["order_id"],
                    "order_no": draft["order_no"],
                    "question": draft["question"],
                }
            )
            if not isinstance(decision, dict):
                raise ValueError("无效的断点恢复指令")
            if (
                decision.get("draft_id") != draft["draft_id"]
                or decision.get("request_id") != draft.get("request_id")
                or draft["order_id"] != draft_row.order_id
            ):
                raise ValueError("恢复指令与已持久化的业务决策记录不一致")

            cur_messages = list(state.get("messages") or [])
            if decision.get("action") == "cancel":
                writer(sse("status", {"message": "正在取消售后申请"}))
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": draft["tool_call_id"],
                    "content": json.dumps(
                        {"status": "cancelled", "message": "用户已取消售后申请"},
                        ensure_ascii=False,
                    ),
                }
                cur_messages.append(tool_msg)
                return {
                    "messages": cur_messages,
                    "pending_draft": None,
                    "result": AgentResult(
                        route="answer",
                        order_id=draft["order_id"],
                        message="已取消，未提交售后申请",
                    ),
                }

            if decision.get("action") == "confirm":
                writer(sse("status", {"message": "正在提交售后工单"}))
                trace.stage = "order_check"
                owned = await run_in_threadpool(
                    find_owned_order, session, current_user, draft_row.order_id
                )
                if owned is None:
                    raise PermissionError("订单不存在或无权访问")
                trace.stage = "create_ticket"
                ticket = await run_in_threadpool(
                    create_ticket,
                    session,
                    current_user,
                    agentticketsInput(
                        order_id=draft_row.order_id,
                        question=draft_row.question,
                    ),
                    draft_row.idempotency_key,
                )
                ticket_view = agentticketsResult.model_validate(ticket)
                tool_msg = {
                    "role": "tool",
                    "tool_call_id": draft["tool_call_id"],
                    "content": json.dumps(
                        {
                            "status": "created",
                            "ticket_code": ticket.code,
                            "ticket_id": ticket.id,
                            "order_no": draft["order_no"],
                            "question": ticket.question,
                        },
                        ensure_ascii=False,
                    ),
                }
                cur_messages.append(tool_msg)
                return {
                    "messages": cur_messages,
                    "pending_draft": None,
                    "result": AgentResult(
                        route="answer",
                        order_id=draft_row.order_id,
                        message=(
                            f"已为你提交订单 {draft['order_no']} 的售后申请"
                            f"（工单编号：{ticket.code}），可在下方查看处理进度。"
                        ),
                        ticket=ticket_view,
                    ),
                }
            raise ValueError("不支持的确认动作")

        trace.stage = "graph_build"
        agent_graph = build_agent_graph(
            _unused_node,
            _unused_node,
            confirm_ticket_node=confirm_ticket_node,
            checkpointer=checkpointer,
        )
        resume_cmd = Command(
            resume={
                "draft_id": turn.draft_id,
                "request_id": turn.request_id,
                "action": turn.action,
                "question": turn.question,
            }
        )
        graph_config = {
            "configurable": {"thread_id": turn.conversation_id},
            "recursion_limit": MAX_AGENT_TURNS * 2 + 4,
        }
        final_state: AgentGraphState = {}
        trace.stage = "graph_run"
        async with aclosing(
            agent_graph.astream(
                resume_cmd,
                config=graph_config,
                stream_mode=["custom", "values"],
            )
        ) as graph_stream:
            async for mode, data in graph_stream:
                if mode == "custom":
                    yield data
                else:
                    final_state = data

        trace.stage = "graph_result"
        result = final_state.get("result")
        if result is None or final_state.get("request_id") != turn.request_id:
            raise ValueError("断点恢复未生成有效的最终结果")

        resume_tool_msgs = [
            msg
            for msg in (final_state.get("messages") or [])
            if isinstance(msg, dict)
            and msg.get("role") == "tool"
            and msg.get("tool_call_id") == draft_row.tool_call_id
        ]
        trace.stage = "complete_turn"
        result = await run_in_threadpool(
            complete_turn, session, turn, result, resume_tool_msgs
        )
        if checkpointer is not None:
            trace.stage = "checkpoint_reset"
            await checkpointer.adelete_thread(turn.conversation_id)
        yield sse("delta", {"content": result.message})
        yield sse("done", result.model_dump(mode="json"))
    except PermissionError as exc:
        trace.report("resume_permission_denied", exc)
        yield sse("error", {"code": 404, "message": "订单不存在或无权访问"})
    except Exception as exc:
        trace.report("resume_failed", exc)
        yield sse("error", {"code": 500, "message": "售后申请处理异常，请刷新对话查看最新状态"})
    except (CancelledError, GeneratorExit):
        if not trace.reported and not (turn and turn.finished):
            trace.report("stream_cancelled")
        raise
    finally:
        if not turn.finished:
            with CancelScope(shield=True):
                try:
                    await run_in_threadpool(release_resume_lock, session, turn)
                except Exception as exc:
                    trace.report("cleanup_failed", exc)
                    raise
