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
from ..schemas.agent import AgentInput, AgentResult, StreamAnswerMetadata
from .agent import (
    MAX_AGENT_TURNS,
    ORDER_TOOL,
    STREAM_FORMAT_RULE,
    STREAM_SYSTEM_PROMPT,
    execute_order_tool,
    lookup_orders,
)
from .conversations import ChatTurn, append_message, complete_turn, fail_turn
from .json_stream import partial_message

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
    partial_text = ""
    try:
        # 历史可能要求“只回复某几个字”，本轮再次明确机器读取的输出格式。
        format_message = {"role": "system", "content": STREAM_FORMAT_RULE}
        messages.append(format_message)
        if turn is not None:
            await run_in_threadpool(append_message, session, turn, format_message)
        if turn is not None:
            yield sse("conversation", {"id": turn.conversation_id, "title": turn.title})
        for _ in range(MAX_AGENT_TURNS):
            yield sse("status", {"message": "正在处理你的问题"})
            stream = await request.app.state.llm_client.chat.completions.create(
                model=request.app.state.settings.openai_model,
                messages=messages,
                tools=ORDER_TOOL,
                tool_choice="auto",
                stream=True,
            )
            calls: dict[int, dict] = {}
            header = ""
            text = ""
            metadata = None
            finish_reason = None
            raw_output = ""
            json_mode = False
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
                        fragment = delta.content
                        raw_output += fragment
                        if len(raw_output) > 20000:
                            raise ValueError("回答过长")
                        decoded = partial_message(raw_output)
                        if decoded is not None:
                            json_mode = True
                            fragment = decoded[len(text) :]
                            if len(decoded) > 2000:
                                raise ValueError("回答正文过长")
                            text = decoded
                            partial_text = text
                            if fragment:
                                yield sse("delta", {"content": fragment})
                            continue
                        if json_mode:
                            continue
                        if metadata is None:
                            header = (header + fragment).lstrip("\r\n")
                            if "\n" not in header:
                                if len(header) > 512:
                                    raise ValueError("回答元信息过长")
                                continue
                            first_line, fragment = header.split("\n", 1)
                            try:
                                metadata = StreamAnswerMetadata.model_validate_json(first_line)
                            except ValueError:
                                # 完整 JSON 对象可以跨行；等待 message 字段及最终 JSON 校验。
                                if first_line.lstrip().startswith("{"):
                                    continue
                                raise
                            if (
                                metadata.order_id is not None
                                and metadata.order_id not in visible_ids
                            ):
                                raise ValueError("未经核实的订单")
                        if len(text) + len(fragment) > 2000:
                            raise ValueError("回答正文过长")
                        text += fragment
                        partial_text = text
                        if fragment:
                            yield sse("delta", {"content": fragment})
            if calls:
                if finish_reason not in {"tool_calls", "stop"}:
                    raise ValueError("工具参数未完整返回")
                if metadata is not None or json_mode:
                    raise ValueError("模型同时输出了答案与工具调用")
                tool_calls = [calls[index] for index in sorted(calls)]
                messages.append({"role": "assistant", "tool_calls": tool_calls})
                if turn is not None:
                    await run_in_threadpool(append_message, session, turn, messages[-1])
                for call in tool_calls:
                    yield sse("status", {"message": "正在查询订单"})
                    observation, ids = await run_in_threadpool(
                        execute_order_tool,
                        call["function"]["name"],
                        call["function"]["arguments"],
                        session,
                        current_user,
                    )
                    visible_ids.update(ids)
                    tool_result = json.loads(observation)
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
            if finish_reason != "stop":
                raise ValueError("模型未返回有效答案")
            if json_mode or (metadata is None and raw_output.lstrip().startswith("{")):
                result = AgentResult.model_validate_json(raw_output)
                if result.order_id is not None and result.order_id not in visible_ids:
                    raise ValueError("未经核实的订单")
            elif metadata is not None:
                result = AgentResult(message=text, **metadata.model_dump())
            else:
                raise ValueError("模型未返回有效答案")
            if turn is not None:
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump())
            return
        raise ValueError("问答模型未在限定轮次内完成回答")
    except OpenAIError as error:
        logger.exception("流式问答模型请求失败 (%s)", type(error).__name__)
        if last_orders is None and payload.message.strip().rstrip("。！!?？") in {
            "查询我的订单",
            "查一下我的订单",
            "查看我的订单",
        }:
            observation, _ = await run_in_threadpool(lookup_orders, session, current_user, None)
            last_orders = json.loads(observation)
        if last_orders is not None:
            orders = last_orders["orders"]
            lines = [
                f"{row['order_no']}｜{row['status_label']}｜金额 {row['amount']}" for row in orders
            ]
            details = "\n".join(lines) if lines else "当前查询没有匹配的订单。"
            if last_orders["truncated"]:
                details += "\n仅显示前 10 条。"
            result = AgentResult(
                route="answer",
                message=f"模型暂时不可用，以下是系统查到的订单数据：\n{details}"[:2000],
            )
            if turn is not None:
                result = await run_in_threadpool(complete_turn, session, turn, result)
            yield sse("done", result.model_dump())
            return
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
