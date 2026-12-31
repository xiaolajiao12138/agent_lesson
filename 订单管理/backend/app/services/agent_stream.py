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
from langgraph.types import Command, StreamWriter, interrupt
from openai import OpenAIError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from .agent_trace import AgentTrace
from ..models.conversation import ConversationTicketDraft
from ..models.user import User
from ..schemas.agent import (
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
    ORDER_TOOL,
    STREAM_FORMAT_RULE,
    STREAM_SYSTEM_PROMPT,
    approve_tickets,
    execute_order_tool,
    find_owned_order,
    lookup_orders,
)
from .conversations import (
    ChatTurn,
    append_message,
    complete_turn,
    fail_turn,
    pause_turn,
    release_resume_lock,
)
from .json_stream import StreamAnswerParser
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


def route_after_model(state: AgentGraphState) -> Literal["tools", "__end__"]:
    """模型节点执行后的条件边路由：决定进入工具节点还是直接结束状态图。

    - 若客户端已断线（`disconnected=True`）或本轮未请求调用工具（`tool_calls` 为空），路由至 `END`；
    - 若已完成第 `MAX_AGENT_TURNS` 轮模型推理仍继续请求调工具，直接路由至 `END` 交由外层触发超轮数熔断，
      避免额外执行一次无意义的工具查询；
    - 其余情况路由至 `"tools"` 节点执行工具。
    """
    if state.get("disconnected"):
        return END
    if not state.get("tool_calls"):
        return END
    if state.get("rounds", 0) >= MAX_AGENT_TURNS:
        return END
    return "tools"


def route_after_tools(state: AgentGraphState) -> Literal["model", "confirm_ticket", "__end__"]:
    """工具节点执行后的条件边路由：断线提前结束；生成了售后草稿则进入人工确认节点；否则回到模型节点。"""
    if state.get("disconnected"):
        return END
    if state.get("pending_draft"):
        return "confirm_ticket"
    return "model"


def build_agent_graph(model_node, tool_node, confirm_ticket_node=None, checkpointer=None):
    """构建并编译 `START -> model ↔ tools -> (confirm_ticket) -> END` 的多轮状态图。"""
    builder = StateGraph(AgentGraphState)
    builder.add_node("model", model_node)
    builder.add_node("tools", tool_node)
    if confirm_ticket_node is not None:
        builder.add_node("confirm_ticket", confirm_ticket_node)
        builder.add_edge("confirm_ticket", END)
        tools_mapping = {"model": "model", "confirm_ticket": "confirm_ticket", END: END}
    else:
        tools_mapping = {"model": "model", END: END}
    builder.add_edge(START, "model")
    builder.add_conditional_edges(
        "model",
        route_after_model,
        {"tools": "tools", END: END},
    )
    builder.add_conditional_edges(
        "tools",
        route_after_tools,
        tools_mapping,
    )
    return builder.compile(checkpointer=checkpointer)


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
    # partial_text：持续记录已经推给前端的增量正文文本。
    # 如果生成中途用户断连或上游报错，finally 块会把 partial_text 写入数据库，
    # 避免用户明明在屏幕上看到了半段回答、刷新页面后却凭空消失。
    partial_text = ""
    trace = AgentTrace(request, turn, "prepare_messages")
    trace.fields["model"] = getattr(request.app.state.settings, "openai_model", None)
    try:
        # ---------------------------------------------------------------------
        # 步骤 2：每轮动态注入格式重申指令，并第一时间下发会话元信息
        # ---------------------------------------------------------------------
        # 为什么每轮都追加一次 STREAM_FORMAT_RULE（system 消息）：
        # - 多轮长对话后，用户历史里可能出现“只回复两个字”等干扰，容易冲淡开头的系统提示词；
        # - 利用模型的近因偏置（Recency Bias）在队尾重申 JSON 协议，可大幅降低后期格式崩坏率。
        format_message = {"role": "system", "content": STREAM_FORMAT_RULE}
        messages.append(format_message)
        if turn is not None:
            # 为什么同步 SQLAlchemy 操作必须包裹在 `run_in_threadpool` 中：
            # - FastAPI 异步生成器运行在单线程 AsyncIO 事件循环上；
            # - 直接调用同步 DB I/O 会卡死整个事件循环，导致高并发下其他用户的 SSE 推送全部停顿；
            # - 放到线程池执行是“保留同步 ORM 生态 + 兼顾异步流式并发”最务实的工程折中方案。
            trace.stage = "append_message"
            await run_in_threadpool(append_message, session, turn, format_message)
        if turn is not None:
            # 开局立即把 conversation_id 和 title 推给前端：
            # 即使后续模型报错或用户中途点停止，前端也已经持有会话 ID，可稳定展示历史与恢复上下文。
            yield sse("conversation", {"id": turn.conversation_id, "title": turn.title})

        # ---------------------------------------------------------------------
        # 步骤 3：确定性规则短路（Deterministic Fast-Path）
        # ---------------------------------------------------------------------
        # 为什么对明确的“转人工”快捷口令直接短路返回而不调用大模型：
        # - 对比全部交给 LLM 决策：规则短路实现 0ms 模型等待、0 Token 消耗，且 100% 稳定触发 route="transfer"；
        # - 即使大模型服务抖动或欠费，用户的“转人工”逃生通道依然可用。
        if payload.message.strip().rstrip("。！!?？") in {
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
        if checkpointer is not None and turn is not None:
            # 新提问已通过 begin_turn 确认无未决草稿并持有排他锁，清理同线程历史终态快照避免旧状态串入
            trace.stage = "checkpoint_reset"
            await checkpointer.adelete_thread(turn.conversation_id)

        async def model_node(state: AgentGraphState, writer: StreamWriter) -> AgentGraphState:
            """LangGraph 模型推理节点：发起流式请求、增量推送 `delta` 并聚合工具调用或终态答案。"""
            nonlocal partial_text
            rounds = state.get("rounds", 0) + 1
            answering_tickets = state.get("answering_tickets", False)
            cur_messages = list(state.get("messages") or messages)
            cur_visible = set(state.get("visible_ids") or visible_ids)
            trace.fields.update(round=rounds, finish_reason=None, raw_chars=0, text_chars=0)
            writer(sse("status", {"message": "正在处理你得问题"}))
            trace.stage = "model_request"
            stream = await request.app.state.llm_client.chat.completions.create(
                model=request.app.state.settings.openai_model,
                messages=cur_messages,
                **(
                    {"response_format": {"type": "json_object"}}
                    if answering_tickets
                    else {"tools": ORDER_TOOL, "tool_choice": "auto"}
                ),
                stream=True,
            )
            calls: dict[int, dict] = {}
            answer = StreamAnswerParser(cur_visible, answering_tickets or ticket_query)
            finish_reason = None
            try:
                trace.stage = "model_stream"
                async with stream:
                    async for chunk in stream:
                        if await request.is_disconnected():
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
                                await delta_consumed.wait()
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
            finally:
                trace.fields.update(raw_chars=len(answer.raw_output), text_chars=len(answer.text))

        async def tool_node(state: AgentGraphState, writer: StreamWriter) -> AgentGraphState:
            """LangGraph 工具执行节点：执行只读工具，或在进入暂停节点前校验本人订单归属并固化售后草稿。"""
            trace.stage = "tool_node"
            if await request.is_disconnected():
                return {"disconnected": True}
            tool_calls = state.get("tool_calls", [])
            answering_tickets = state.get("answering_tickets", False)
            cur_messages = list(state.get("messages") or messages)
            cur_visible = set(state.get("visible_ids") or visible_ids)
            prepared_draft: dict | None = None

            assistant_call_msg = {"role": "assistant", "tool_calls": tool_calls}
            cur_messages.append(assistant_call_msg)
            if turn is not None:
                trace.stage = "append_message"
                await run_in_threadpool(append_message, session, turn, assistant_call_msg)

            for call in tool_calls:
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
                        cur_messages.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        if turn is not None:
                            trace.stage = "append_message"
                            await run_in_threadpool(append_message, session, turn, cur_messages[-1])
                        continue
                    try:
                        args = PrepareAfterSalesArgs.model_validate_json(
                            call["function"]["arguments"]
                        )
                    except ValueError:
                        obs = json.dumps({"error": "售后申请草稿参数无效"}, ensure_ascii=False)
                        cur_messages.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        if turn is not None:
                            trace.stage = "append_message"
                            await run_in_threadpool(append_message, session, turn, cur_messages[-1])
                        continue

                    writer(sse("status", {"message": "正在核实订单并生成售后草稿"}))
                    trace.stage = "order_check"
                    order_row = await run_in_threadpool(
                        find_owned_order, session, current_user, args.order_ref
                    )
                    if order_row is None:
                        obs = json.dumps(
                            {"error": "订单不存在或无权访问，请先与用户核实正确的本人订单号"},
                            ensure_ascii=False,
                        )
                        cur_messages.append(
                            {"role": "tool", "tool_call_id": call["id"], "content": obs}
                        )
                        if turn is not None:
                            trace.stage = "append_message"
                            await run_in_threadpool(append_message, session, turn, cur_messages[-1])
                        continue

                    cur_visible.add(order_row.id)
                    draft_id = uuid4().hex
                    prepared_draft = {
                        "draft_id": draft_id,
                        "request_id": state.get("request_id") or (turn.request_id if turn else ""),
                        "order_id": order_row.id,
                        "order_no": order_row.order,
                        "question": args.question,
                        "tool_call_id": call["id"],
                        "idempotency_key": f"hitl-{draft_id}",
                    }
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
                    request.app.state.settings,
                )
                cur_visible.update(ids)
                tool_result = json.loads(observation)
                if tool_name == "approve_tickets" and "tickets" in tool_result:
                    answering_tickets = True
                if tool_name == "search_ticket_summaryArgs" and "total_count" in tool_result:
                    answering_tickets = True
                cur_messages.append(
                    {
                        "role": "tool",
                        "tool_call_id": call["id"],
                        "content": observation,
                    }
                )
                if turn is not None:
                    trace.stage = "append_message"
                    await run_in_threadpool(append_message, session, turn, cur_messages[-1])

            return {
                "messages": cur_messages,
                "visible_ids": sorted(cur_visible),
                "tool_calls": [],
                "answering_tickets": answering_tickets,
                "pending_draft": prepared_draft,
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
        )
        graph_config: dict = {"recursion_limit": MAX_AGENT_TURNS * 2 + 4}
        if checkpointer is not None and turn is not None:
            graph_config["configurable"] = {"thread_id": turn.conversation_id}

        initial_state: AgentGraphState = {
            "rounds": 0,
            "request_id": turn.request_id if turn is not None else "",
            "messages": list(messages),
            "visible_ids": sorted(visible_ids),
            "tool_calls": [],
            "answering_tickets": False,
            "pending_draft": None,
            "result": None,
            "disconnected": False,
        }

        final_state: AgentGraphState = {}
        saw_interrupt = False
        trace.stage = "graph_run"
        async with aclosing(
            agent_graph.astream(
                initial_state,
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

        # 先识别并核对实际持久化中断，完成业务挂起落库并发送 approval_required 后立即释放本次 SSE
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
            result = await run_in_threadpool(complete_turn, session, turn, result)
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
        if turn is not None and not turn.finished:
            # 为什么必须用 `CancelScope(shield=True)` 包裹 `fail_turn`：
            # - 当浏览器主动断开（如 AbortController 停止、切页或刷新）时，ASGI 服务器会取消当前协程；
            # - 在已取消的协程上下文中，任何普通的 `await` 都会立刻再次抛出 `CancelledError`；
            # - 如果不加 `shield=True` 屏蔽外层取消信号，`await run_in_threadpool(fail_turn, ...)` 根本来不及执行，
            #   导致数据库里会话表的并发锁 `active_request_id` 永远无法释放，用户后续发起提问会持续报 409 冲突！
            # - 同时把 `partial_text` 一并传给 `fail_turn` 落库，保留中断前已经展示给用户的半段正文。
            with CancelScope(shield=True):
                try:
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
