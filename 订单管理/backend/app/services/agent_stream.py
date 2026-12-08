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
    return f"event: {event}\ndata: {json.dumps(data, ensure_ascii=False)}\n\n"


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
    visible_ids: set[str] = set()
    last_orders = None
    answering_tickets = False
    partial_text = ""
    try:
        # 历史可能要求“只回复某几个字”，本轮再次明确机器读取的输出格式。
        format_message = {"role": "system", "content": STREAM_FORMAT_RULE}
        messages.append(format_message)
        if turn is not None:
            await run_in_threadpool(append_message, session, turn, format_message)
        if turn is not None:
            yield sse("conversation", {"id": turn.conversation_id, "title": turn.title})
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
        for _ in range(MAX_AGENT_TURNS):
            yield sse("status", {"message": "正在处理你的问题"})
            stream = await request.app.state.llm_client.chat.completions.create(
                model=request.app.state.settings.openai_model,
                messages=messages,
                **(
                    {"response_format": {"type": "json_object"}}
                    if answering_tickets
                    else {"tools": ORDER_TOOL, "tool_choice": "auto"}
                ),
                stream=True,
            )
            print(stream)
            calls: dict[int, dict] = {}
            answer = StreamAnswerParser(visible_ids, answering_tickets)
            finish_reason = None
            async with stream:
                async for chunk in stream:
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
                    if delta.content and not calls:
                        fragment = answer.feed(delta.content)
                        partial_text = answer.text
                        if fragment:
                            yield sse("delta", {"content": fragment})
            if calls:
                if finish_reason not in {"tool_calls", "stop"}:
                    raise ValueError("工具参数未完整返回")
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
                            }.get(tool_name, "正在查询")
                        },
                    )
                    observation, ids = await run_in_threadpool(
                        execute_order_tool,
                        call["function"]["name"],
                        call["function"]["arguments"],
                        session,
                        current_user,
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
        yield sse("error", {"code": 502, "message": "问答模型暂时不可用，请重试"})
    except ValueError:
        logger.exception("流式问答输出校验失败")
        yield sse("error", {"code": 502, "message": "未能获得完整有效的回答，请重试"})
    except Exception:
        logger.exception("流式问答处理失败")
        yield sse("error", {"code": 500, "message": "问答服务发生错误，请重试"})
    finally:
        if turn is not None and not turn.finished:
            # 浏览器断开也保留问题与已生成文字，并释放当前会话的回答锁。
            with CancelScope(shield=True):
                await run_in_threadpool(
                    fail_turn,
                    session,
                    turn,
                    partial_text,
                    "回答中断或生成失败",
                    "interrupted",
                )
