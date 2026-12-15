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
   - 方案 A（当前采用）：基于 OpenAI 异步 SDK 手写 `for _ in range(MAX_AGENT_TURNS)` 显式工具循环。
   - 方案 B（编排框架）：使用 LangGraph（状态图）、LangChain `AgentExecutor`、OpenAI Agents SDK 或 AutoGen。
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
import logging
import re
from collections.abc import AsyncIterator

from anyio import CancelScope
from fastapi import Request
from openai import OpenAIError
from sqlalchemy.orm import Session
from starlette.concurrency import run_in_threadpool

from ..models.user import User
from ..schemas.agent import AgentInput, AgentResult
from .agent import (
    MAX_AGENT_TURNS,
    ORDER_TOOL,
    STREAM_FORMAT_RULE,
    STREAM_SYSTEM_PROMPT,
    approve_tickets,
    execute_order_tool,
    lookup_orders,
)
from .conversations import ChatTurn, append_message, complete_turn, fail_turn
from .json_stream import StreamAnswerParser

logger = logging.getLogger(__name__)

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
    4. 进入 `for _ in range(MAX_AGENT_TURNS)` Agent 循环：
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
    last_orders = None
    # answering_tickets：标记本轮是否刚成功执行过 approve_tickets 工具拿到了工单数据。
    # 一旦为 True，下一轮请求模型时将关闭 `tools` 并切换为 `response_format={"type": "json_object"}`，
    # 一方面避免模型重复调工具，另一方面强制模型按合法 JSON 输出总结。
    answering_tickets = False
    ticket_query = _is_ticket_query(payload.message, messages)
    # partial_text：持续记录已经推给前端的增量正文文本。
    # 如果生成中途用户断连或上游报错，finally 块会把 partial_text 写入数据库，
    # 避免用户明明在屏幕上看到了半段回答、刷新页面后却凭空消失。
    partial_text = ""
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
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump())
            return

        # ---------------------------------------------------------------------
        # 步骤 4：Agent 核心主循环（Function Calling / ReAct Loop，带最大步数保护）
        # ---------------------------------------------------------------------
        # 每一轮循环代表一次完整的大模型推理调用：
        # - 若模型返回 tool_calls -> 执行工具 -> 把 Observation 写回 messages -> 进入下一轮；
        # - 若模型返回正文内容 -> 解析校验 -> 落库并推送 done -> 结束循环。
        # 通过 `range(MAX_AGENT_TURNS)` 强制限制最大步数，杜绝模型死循环调工具导致请求挂死与 Token 爆炸。
        for _ in range(MAX_AGENT_TURNS):
            yield sse("status", {"message": "正在处理你的问题"})
            stream = await request.app.state.llm_client.chat.completions.create(
                model=request.app.state.settings.openai_model,
                messages=messages,
                **(
                    # 为什么 `response_format` 与 `tools` 互斥动态切换，而不同时传入：
                    # - 许多 OpenAI 兼容模型（如通义千问等）在同时传 `tools` 与 `response_format={"type": "json_object"}`
                    #   时会直接返回 400 错误，或静默导致 Function Calling 失效；
                    # - 因此在需要查工具阶段开放 `tools` + `tool_choice="auto"` 由模型自主决策；
                    # - 查完 `approve_tickets` 拿到工单结果后，切到 `json_object` 强制收敛为结构化回答并禁止继续调工具。
                    {"response_format": {"type": "json_object"}}
                    if answering_tickets
                    else {"tools": ORDER_TOOL, "tool_choice": "auto"}
                ),
                stream=True,
            )
            # calls：按 tool_call 的 `index` 聚合流式分片（支持模型单轮并行调用多个工具 Parallel Tool Calls）。
            # - 原理：流式响应中，OpenAI 协议会把一个工具调用拆成多个 chunk：
            #   首个 chunk 通常带 `id` 和 `function.name`，后续多个 chunk 逐段吐出 `function.arguments` 的 JSON 碎片；
            # - 必须按 index 完整拼接后才能反序列化执行，绝不能在收到半截分片时就尝试解析。
            calls: dict[int, dict] = {}
            # 为本轮推理创建独立的增量 JSON 解析器，负责实时剥离 JSON 外壳、仅吐出 `message` 文本并做白名单校验。
            answer = StreamAnswerParser(visible_ids, answering_tickets or ticket_query)
            finish_reason = None
            async with stream:
                async for chunk in stream:
                    # 主动检测客户端是否已断开 HTTP 连接（例如用户点击“停止生成”、刷新或关闭标签页）：
                    # 及时 return 退出 `async with stream` 关闭上游流，既停止浪费 Token，又触发 finally 释放会话锁。
                    if await request.is_disconnected():
                        return
                    # 部分厂商在流末尾会发送只含 usage 统计、choices 为空的心跳/统计帧，需跳过。
                    if not chunk.choices:
                        continue
                    finish_reason = chunk.choices[0].finish_reason or finish_reason
                    delta = chunk.choices[0].delta
                    # 分支 A：收集并拼接本 chunk 中的工具调用分片。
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
                    # 分支 B：仅在当前尚未出现工具调用时，把模型增量内容送入 JSON 状态机提取正文并推给前端。
                    # 这样既防止工具调用参数泄露到聊天正文，也避免模型吐出的 `{"route":...}` 原始 JSON 暴露给用户。
                    if delta.content and not calls:
                        fragment = answer.feed(delta.content)
                        partial_text = answer.text
                        if fragment:
                            yield sse("delta", {"content": fragment})

            # -----------------------------------------------------------------
            # 步骤 4.1：若本轮模型发起了工具调用 -> 校验、执行并把结果回填上下文
            # -----------------------------------------------------------------
            if calls:
                # 完整性守卫 1：如果流因达到 max_tokens（length）或风控中止而结束，
                # 拼接出的 `arguments` 很可能是残缺 JSON，直接抛 ValueError 拒绝执行。
                if finish_reason not in {"tool_calls", "stop"}:
                    raise ValueError("工具参数未完整返回")
                # 完整性守卫 2：禁止单轮既向前端推送了正文又发起工具调用，
                # 否则前面已显示在屏幕上的半截文字会与下一轮工具重答内容拼在一起形成错乱输出。
                if answer.has_answer:
                    raise ValueError("模型同时输出了答案与工具调用")
                # 按 index 升序整理完整的 tool_calls 列表，遵循 OpenAI 消息协议先追加 assistant(tool_calls) 消息。
                tool_calls = [calls[index] for index in sorted(calls)]
                messages.append({"role": "assistant", "tool_calls": tool_calls})
                if turn is not None:
                    await run_in_threadpool(append_message, session, turn, messages[-1])
                # 依次执行每个工具，将业务查询结果作为 `role="tool"` 观察消息（Observation）写回对话历史。
                for call in tool_calls:
                    tool_name = call["function"]["name"]
                    # 在耗时工具执行前先推送细粒度状态提示，提升流式交互体验。
                    yield sse(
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
                    # 工具内部会执行同步 SQLAlchemy 查询/知识库检索，必须放进线程池防止阻塞事件循环。
                    observation, ids = await run_in_threadpool(
                        execute_order_tool,
                        call["function"]["name"],
                        call["function"]["arguments"],
                        session,
                        current_user,
                        request.app.state.settings,
                    )
                    # 将工具返回的可信 ID 集合并入本会话白名单（知识库工具返回空集合，不会污染订单白名单）。
                    visible_ids.update(ids)
                    tool_result = json.loads(observation)
                    if tool_name == "approve_tickets" and "tickets" in tool_result:
                        answering_tickets = True
                    if tool_name == "search_ticket_summaryArgs" and "total_count" in tool_result:
                        answering_tickets = True
                    if "orders" in tool_result:
                        last_orders = tool_result
                    # 按 OpenAI Tool Calling 规范，每条 tool 消息必须携带对应的 `tool_call_id` 以便模型对齐结果。
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": observation,
                        }
                    )
                    if turn is not None:
                        await run_in_threadpool(append_message, session, turn, messages[-1])
                # 带着最新工具观察结果进入下一轮循环，由模型基于真实数据继续推理或生成最终答案。
                continue

            # -----------------------------------------------------------------
            # 步骤 4.2：本轮无工具调用 -> 终态校验、会话落库并推送 `done` 事件
            # -----------------------------------------------------------------
            result = answer.finish(finish_reason)
            if turn is not None:
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump())
            return

        # 兜底熔断：跑满 MAX_AGENT_TURNS 轮仍未收敛出最终回答（例如模型一直重复调工具），主动报错终止。
        raise ValueError("问答模型未在限定轮次内完成回答")

    # -------------------------------------------------------------------------
    # 步骤 5：分层异常捕获与 SSE 优雅降级
    # -------------------------------------------------------------------------
    # 为什么在生成器内部捕获异常并 `yield sse("error", ...)`，而不是直接把异常抛给 FastAPI：
    # - 一旦 HTTP 200 的 SSE 流已经开始下发（例如已经发过 `conversation` / `status`），HTTP 状态码无法再改成 500/502；
    # - 直接抛异常只会让底层 TCP 连接突然断开，前端看不到明确原因；
    # - 转为结构化 `error` 事件可让前端精准弹窗提示用户重试，同时后端用 logger.exception 保留完整堆栈便于排障。
    except OpenAIError:
        logger.exception("流式问答模型请求失败")
        vaildateanswer = is_order_ticket(payload.message, messages)
        if not partial_text and vaildateanswer is not None:
            try:
                # 同步查库放进线程池，避免阻塞 FastAPI 异步事件循环
                fallback_text = await run_in_threadpool(
                    fallback_message, vaildateanswer, session, current_user
                )
                result = AgentResult(route="answer", order_id=None, message=fallback_text)
                if turn is not None:
                    # 必须落库并把 turn.finished 置为 True，否则 finally 会误标成 interrupted
                    result = await run_in_threadpool(complete_turn, session, turn, result)
                yield sse("delta", {"content": result.message})
                yield sse("done", result.model_dump())
                return
            except Exception:
                logger.exception("模型不可用时的本地降级查询失败")
        yield sse("error", {"code": 502, "message": "问答模型暂时不可用，请重试"})
    except ValueError:
        # 记录模型原始输出 `answer.raw_output`，这是排查提示词跑偏、JSON 格式损坏或订单越权拦截的关键现场证据。
        logger.exception(
            "流式问答输出校验失败，模型原始输出=%r", locals().get("answer") and answer.raw_output
        )
        yield sse("error", {"code": 502, "message": "未能获得完整有效的回答，请重试"})
    except Exception:
        logger.exception("流式问答处理失败")
        yield sse("error", {"code": 500, "message": "问答服务发生错误，请重试"})

    # -------------------------------------------------------------------------
    # 步骤 6：不可打断的终态清理与防锁泄漏兜底（finally + CancelScope Shield）
    # -------------------------------------------------------------------------
    finally:
        if turn is not None and not turn.finished:
            # 为什么必须用 `CancelScope(shield=True)` 包裹 `fail_turn`：
            # - 当浏览器主动断开（如 AbortController 停止、切页或刷新）时，ASGI 服务器会取消当前协程；
            # - 在已取消的协程上下文中，任何普通的 `await` 都会立刻再次抛出 `CancelledError`；
            # - 如果不加 `shield=True` 屏蔽外层取消信号，`await run_in_threadpool(fail_turn, ...)` 根本来不及执行，
            #   导致数据库里会话表的并发锁 `active_request_id` 永远无法释放，用户后续发起提问会持续报 409 冲突！
            # - 同时把 `partial_text` 一并传给 `fail_turn` 落库，保留中断前已经展示给用户的半段正文。
            with CancelScope(shield=True):
                await run_in_threadpool(
                    fail_turn,
                    session,
                    turn,
                    partial_text,
                    "回答中断或生成失败",
                    "interrupted",
                )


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
            f"- {item['order_no']} |{item['status_label']}| 金额:{item['amount']}"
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
