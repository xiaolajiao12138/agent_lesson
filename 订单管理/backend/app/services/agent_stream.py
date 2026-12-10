"""将模型增量响应通过 yield 转成 SSE；工具参数与元信息不显示在正文中。"""

import json
import logging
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
    execute_order_tool,
)
from .conversations import ChatTurn, append_message, complete_turn, fail_turn
from .json_stream import StreamAnswerParser

logger = logging.getLogger(__name__)


def sse(event: str, data: dict) -> str:
    """按 SSE（Server-Sent Events）协议格式拼装事件帧。

    为什么必须以两个换行符 `\\n\\n` 结尾且设 ensure_ascii=False：
    - SSE 规范以空行（\\n\\n）作为单条事件边界；不加双换行前端流式解析器会一直等待导致卡住。
    - ensure_ascii=False 让中文直接输出而不是 \\uXXXX，减小传输体积并便于浏览器 Network 直接排查。
    """
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


def _history_visible_order_ids(messages: list[dict]) -> set[str]:
    """从当前会话已保存的历史工具结果中恢复已核实的订单 ID。

    为什么需要这个方法 / 不加会怎么样：
    - 后端为了防模型编造订单 ID，会校验模型返回的 order_id 是否在 visible_ids 集合中。
    - 如果只在“本轮”调用 lookup_orders 时才往 visible_ids 加 ID，那么在多轮对话中
      （例如第 1 轮查了订单，第 2 轮用户直接说“帮我把这个订单转人工”），模型直接沿用历史里的 order_id
      而不重新调工具，就会误报“未经核实的订单”。
    """
    ids: set[str] = set()
    for item in messages:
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
    """判断本轮是否属于工单查询或针对上轮工单结果的追问。

    为什么需要这个方法 / 不加会怎么样：
    - 多轮追问工单或驳回原因时，模型有时不调用工具而是直接输出纯文本。
    - 不加此判断的话，StreamAnswerParser 仅在“本轮调用了 approve_tickets”时才兼容纯文本，
      会导致这类追问在解析第一行 JSON 元信息时直接抛 ValueError 报错。
    - 同时显式排除“转人工/提交工单/建单”等建单意图，避免把需要 route="transfer" 的建单请求误当成纯文本查询。
    """
    text = message.strip()
    if any(word in text for word in ("转人工", "人工客服", "提交工单", "创建工单", "建单")):
        return False
    if "工单" in text:
        return True
    # 如果会话中刚查过工单，且用户在追问审批/驳回/原因等，也按工单问答兼容。
    if any(word in text for word in ("驳回", "通过", "待审核", "待审批", "审批", "原因")):
        for item in reversed(messages):
            if item.get("role") == "tool":
                try:
                    data = json.loads(item.get("content") or "")
                except ValueError:
                    return False
                return isinstance(data, dict) and "tickets" in data
    return False


async def stream_agent_answer(
    payload: AgentInput,
    request: Request,
    session: Session,
    current_user: User,
    turn: ChatTurn | None = None,
) -> AsyncIterator[str]:
    messages = (
        turn.messages
        if turn is not None
        else [
            {"role": "system", "content": STREAM_SYSTEM_PROMPT},
            *[item.model_dump() for item in payload.history],
            {"role": "user", "content": payload.message},
        ]
    )
    # visible_ids：本会话中经后端工具核实过的真实订单 ID 集合（含历史与本轮）。
    # 用于拦截模型幻觉/越权编造的 order_id；不加会导致前端转人工关联到不存在或他人的订单。
    visible_ids: set[str] = _history_visible_order_ids(messages)
    last_orders = None
    # answering_tickets：标记本轮是否刚成功查完 approve_tickets 工具；
    # 为 True 时下一轮模型调用不再传 tools 而改传 response_format=json_object，防止模型反复调工具并强制输出结构化结果。
    answering_tickets = False
    ticket_query = _is_ticket_query(payload.message, messages)
    # partial_text：记录已推送给前端的增量正文；如果中途断连或报错，finally 里会把它落库保存，不至于已显示给用户的文字刷新后凭空消失。
    partial_text = ""
    try:
        # 为什么每轮都追加一次 STREAM_FORMAT_RULE（system 消息）：
        # - 多轮对话后，用户可能在历史里说过“只回复两个字”，容易冲淡最开头的系统提示词；
        # - 不加的话，长对话后期模型更容易忘记输出 JSON 格式而导致解析失败。
        format_message = {"role": "system", "content": STREAM_FORMAT_RULE}
        messages.append(format_message)
        if turn is not None:
            # 为什么同步 DB 操作要用 run_in_threadpool：
            # - FastAPI 流式接口运行在异步事件循环中，SQLAlchemy 同步 Session 会阻塞事件循环；
            # - 不加的话，高并发下一次数据库写入会卡住其他用户的流式推送。
            await run_in_threadpool(append_message, session, turn, format_message)
        if turn is not None:
            # 第一时间把 conversation_id 和 title 推给前端：
            # - 即使后续模型报错或用户中途点停止，前端也已经拿到了会话 ID，方便保留/恢复会话。
            yield sse("conversation", {"id": turn.conversation_id, "title": turn.title})
        # 为什么对明确的“转人工”口令直接短路返回而不调大模型：
        # - 省掉一次大模型调用耗时和 Token 费用，同时保证 100% 稳定触发 route="transfer"（即使模型服务抖动也不影响转人工）。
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
        # 为什么限制最多循环 MAX_AGENT_TURNS 轮：
        # - 每次模型可能先调用工具、拿到结果后再生成回答（或连续多轮查工具）；
        # - 不加轮次上限的话，如果模型陷入死循环反复调工具，会无限消耗 Token 并挂死请求。
        for _ in range(MAX_AGENT_TURNS):
            yield sse("status", {"message": "正在处理你的问题"})
            stream = await request.app.state.llm_client.chat.completions.create(
                model=request.app.state.settings.openai_model,
                messages=messages,
                **(
                    # 为什么 response_format 与 tools 互斥切换：
                    # - 部分 OpenAI 兼容模型（如通义千问）同时传 tools 和 response_format=json_object 会报错或导致工具无法触发；
                    # - 所以查工单拿到结果后关闭 tools 并强制 json_object，其它阶段开放 tools 由模型自动决定是否调用。
                    {"response_format": {"type": "json_object"}}
                    if answering_tickets
                    else {"tools": ORDER_TOOL, "tool_choice": "auto"}
                ),
                stream=True,
            )
            # calls 按 tool_call 的 index 聚合流式分片：
            # - 流式模式下模型会把工具名和 JSON 参数拆成很多小块推送，必须按 index 拼接完整后才能执行；
            # - 不聚合直接解析会因为 JSON 不完整而报错。
            calls: dict[int, dict] = {}
            answer = StreamAnswerParser(visible_ids, answering_tickets or ticket_query)
            finish_reason = None
            async with stream:
                async for chunk in stream:
                    # 检测浏览器是否已断开连接（如用户刷新/点停止）：
                    # - 及时 return 退出生成并触发 finally 释放会话锁；不加的话后端会继续白白消耗模型 Token。
                    if await request.is_disconnected():
                        return
                    if not chunk.choices:
                        continue
                    finish_reason = chunk.choices[0].finish_reason or finish_reason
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
                    # 仅在没有工具调用时把增量文本交给解析器提取 message 并推给前端：
                    # - 防止工具调用的元信息或原始 JSON 括号直接裸露在聊天界面上。
                    if delta.content and not calls:
                        fragment = answer.feed(delta.content)
                        partial_text = answer.text
                        if fragment:
                            yield sse("delta", {"content": fragment})
            if calls:
                # 校验工具调用是否完整结束：如果因长度截断（length）导致 arguments 半截，直接报错而不是拿残缺参数去查库。
                if finish_reason not in {"tool_calls", "stop"}:
                    raise ValueError("工具参数未完整返回")
                # 禁止单轮既输出正文又调工具：防止前面已推给前端的半截正文与后续工具重答拼接成乱码。
                if answer.has_answer:
                    raise ValueError("模型同时输出了答案与工具调用")
                tool_calls = [calls[index] for index in sorted(calls)]
                messages.append({"role": "assistant", "tool_calls": tool_calls})
                if turn is not None:
                    await run_in_threadpool(append_message, session, turn, messages[-1])
                for call in tool_calls:
                    tool_name = call["function"]["name"]
                    yield sse(
                        "status",
                        {
                            "message": {
                                "approve_tickets": "正在查询工单",
                                "lookup_orders": "正在查询订单",
                                "search_knowledgeArgs": "正在检索知识库",
                            }.get(tool_name, "正在查询")
                        },
                    )
                    observation, ids = await run_in_threadpool(
                        execute_order_tool,
                        call["function"]["name"],
                        call["function"]["arguments"],
                        session,
                        current_user,
                        request.app.state.settings,
                    )
                    visible_ids.update(ids)
                    tool_result = json.loads(observation)
                    if tool_name == "approve_tickets" and "tickets" in tool_result:
                        answering_tickets = True
                    if "orders" in tool_result:
                        last_orders = tool_result
                    messages.append(
                        {
                            "role": "tool",
                            "tool_call_id": call["id"],
                            "content": observation,
                        }
                    )
                    if turn is not None:
                        await run_in_threadpool(append_message, session, turn, messages[-1])
                continue
            result = answer.finish(finish_reason)
            if turn is not None:
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump())
            return
        raise ValueError("问答模型未在限定轮次内完成回答")
    except OpenAIError:
        logger.exception("流式问答模型请求失败")
        yield sse("error", {"code": 502, "message": "问答模型暂时不可用，请重试"})
    except ValueError:
        logger.exception(
            "流式问答输出校验失败，模型原始输出=%r", locals().get("answer") and answer.raw_output
        )
        yield sse("error", {"code": 502, "message": "未能获得完整有效的回答，请重试"})
    except Exception:
        logger.exception("流式问答处理失败")
        yield sse("error", {"code": 500, "message": "问答服务发生错误，请重试"})
    finally:
        if turn is not None and not turn.finished:
            # 为什么必须用 CancelScope(shield=True) 包裹 fail_turn：
            # - 当客户端主动断开（AbortController/关页面）时，当前协程正处于取消状态；
            # - 不加 shield=True 的话，await run_in_threadpool(fail_turn, ...) 会立刻被再次取消，
            #   导致数据库里的 active_request_id 永远清不掉，用户接下来的 10 分钟都会一直报 409！
            with CancelScope(shield=True):
                await run_in_threadpool(
                    fail_turn,
                    session,
                    turn,
                    partial_text,
                    "回答中断或生成失败",
                    "interrupted",
                )
