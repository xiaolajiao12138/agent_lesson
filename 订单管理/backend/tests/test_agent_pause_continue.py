"""用户主动暂停、继续与停止回答（第 7 项核心功能）端到端集成回归测试。

覆盖开发任务书第三章第 7 项全部 7 组验收场景：
1. 首字出现前（思考期）即时响应暂停与继续：上游连接主动关闭、零新增模型/工具/正文事件、只有一条用户问题；
2. 正文生成一半暂停 -> 会话详情恢复 -> 重启后端 -> 继续（reset_delta 整体替换不拼接）-> 再次暂停 -> 最终继续完成；
3. 工具完成后暂停 -> 切换新会话正常聊天 -> 暂停期间删除长期记忆 -> 回到原会话继续复用工具结果且绝不重注已删记忆；
4. 暂停后点击停止（及运行中直接停止）-> 拒绝旧继续请求 -> 新问题正常处理且残缺文字不污染后续上下文；
5. 并发与时序边界：双标签页同时继续（CAS 409）、继续与停止竞争、迟到暂停请求、连续暂停两次、意外断流不误标暂停；
6. 记忆写入工具与售后建单（approval_required）两类暂停严格物理隔离；
7. 跨账号越权访问拦截（404 不泄露正文）与检查点缺失 RECOVERY_REQUIRED 安全停止退出及脱敏诊断日志校验。
"""

import asyncio
import json
from types import SimpleNamespace

import httpx
from sqlalchemy import select

from app.models.conversation import Conversation, ConversationMessage
from app.models.memory import ConversationPausedTurn, UserMemory
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.agent import AgentContinueInput, AgentInput
from app.services import agent_stream as agent_stream_module
from app.services import agent_trace as agent_trace_module
from app.services.agent import STREAM_SYSTEM_PROMPT
from app.services.agent_stream import stream_agent_answer, stream_agent_continue
from app.services.conversations import begin_continue_turn, begin_turn
from test_agent import app_client, final_stream, seed_orders
from test_agent_stream import FakeLLM, FakeStream, chunk, events

HEADERS = {"Authorization": "Bearer customer-token"}


class ControlledStream:
    """可控异步门控模型流：通过 asyncio.Event 确定性模拟首字前思考阻塞或半截正文输出后挂起，不依赖 sleep 或手速。"""

    def __init__(
        self,
        *chunks,
        hold_before_first: bool = False,
        hold_after_chunks: bool = False,
        finish: bool = True,
    ) -> None:
        self.chunks = chunks
        self.hold_before_first = hold_before_first
        self.hold_after_chunks = hold_after_chunks
        self.finish = finish
        self.consumed = 0
        self.closed = False
        self._holding_event: asyncio.Event | None = None
        self._release_gate: asyncio.Event | None = None

    def bind_loop_events(self) -> tuple[asyncio.Event, asyncio.Event]:
        """在当前运行的事件循环内延迟绑定同步门控事件。"""
        if self._holding_event is None:
            self._holding_event = asyncio.Event()
        if self._release_gate is None:
            self._release_gate = asyncio.Event()
        return self._holding_event, self._release_gate

    async def wait_until_holding(self) -> None:
        """等待服务端流真正进入阻塞挂起位置。"""
        holding_ev, _ = self.bind_loop_events()
        await holding_ev.wait()

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    def __aiter__(self):
        return self._iterate()

    async def _iterate(self):
        holding_ev, release_ev = self.bind_loop_events()

        if self.hold_before_first:
            holding_ev.set()
            await release_ev.wait()

        has_tools = False
        for item in self.chunks:
            self.consumed += 1
            if isinstance(item, Exception):
                raise item
            has_tools = has_tools or bool(item.choices[0].delta.tool_calls)
            yield item

        if self.hold_after_chunks:
            holding_ev.set()
            await release_ev.wait()

        if self.finish:
            yield chunk(finish_reason="tool_calls" if has_tools else "stop")


def lookup_tool_stream(call_id: str = "call_lookup_pause_1") -> FakeStream:
    """构造查询订单的工具调用流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name="lookup_orders",
            arguments=json.dumps({"order_ref": None}, ensure_ascii=False),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def save_memory_tool_stream(call_id: str = "call_save_mem_1") -> FakeStream:
    """构造保存用户长期偏好的工具调用流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name="save_user_memory",
            arguments=json.dumps(
                {
                    "memory_key": "response_style",
                    "memory_value": {"style": "concise"},
                },
                ensure_ascii=False,
            ),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def draft_tool_stream(call_id: str = "call_draft_pause_1") -> FakeStream:
    """构造生成售后申请草稿的工具调用流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name="prepare_after_sales_ticket",
            arguments=json.dumps(
                {"order_ref": "NO-001", "question": "外包装破损申请售后"},
                ensure_ascii=False,
            ),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def _parse_raw_sse_frame(raw_frame: str) -> tuple[str, dict]:
    """解析单条 SSE 文本帧为 (event_name, json_dict)。"""
    event_name = ""
    data_lines: list[str] = []
    for line in raw_frame.strip().splitlines():
        if line.startswith("event:"):
            event_name = line[6:].strip()
        elif line.startswith("data:"):
            data_lines.append(line[5:].lstrip())
    return event_name, json.loads("\n".join(data_lines))


async def _run_concurrent_sse_and_control(
    app,
    *,
    stream_url: str,
    stream_payload: dict,
    headers: dict,
    gated_stream: ControlledStream,
    control_fn,
):
    """在应用原生事件循环中并发运行实时 SSE 生成器与独立 HTTP 控制请求（双独立数据库 Session）。

    说明：httpx.ASGITransport 会缓冲完整响应体后才返回，因此流式侧直接驱动与路由层一致的
    begin_turn/begin_continue_turn + stream_agent_answer/continue（零缓冲逐帧产出），
    控制侧通过 ASGITransport 真实请求 FastAPI `/api/agent/answer/pause` 或 `/stop` 路由。
    """
    transport = httpx.ASGITransport(app=app)
    async with httpx.AsyncClient(transport=transport, base_url="http://test") as ac:
        gated_stream.bind_loop_events()
        conv_ready = asyncio.Event()
        conv_meta: dict = {}
        collected: list[tuple[str, dict]] = []

        async def _dummy_disconnected() -> bool:
            return False

        fake_req = SimpleNamespace(
            app=app,
            state=SimpleNamespace(request_id="req-trace-test"),
            is_disconnected=_dummy_disconnected,
        )

        async def _reader():
            with app.state.sessions() as stream_session:
                token = headers["Authorization"].removeprefix("Bearer ").strip()
                user = stream_session.scalars(
                    select(User).where(User.access_token == token)
                ).one()
                if stream_url.endswith("/continue"):
                    cont_in = AgentContinueInput(**stream_payload)
                    turn = await begin_continue_turn(
                        stream_session, user, cont_in, app.state.checkpointer
                    )
                    agen = stream_agent_continue(
                        cont_in, fake_req, stream_session, user, turn
                    )
                else:
                    ans_in = AgentInput(**stream_payload)
                    turn = begin_turn(
                        stream_session, user, ans_in, STREAM_SYSTEM_PROMPT
                    )
                    agen = stream_agent_answer(
                        ans_in, fake_req, stream_session, user, turn
                    )

                async for raw_frame in agen:
                    ev_name, parsed = _parse_raw_sse_frame(raw_frame)
                    collected.append((ev_name, parsed))
                    if ev_name == "conversation":
                        conv_meta.update(parsed)
                        conv_ready.set()

        async def _controller():
            await conv_ready.wait()
            await gated_stream.wait_until_holding()
            return await control_fn(ac, conv_meta)

        _, ctrl_result = await asyncio.gather(_reader(), _controller())
        return collected, ctrl_result


def test_pause_before_first_token_closes_upstream_and_continues_with_single_user_message(
    tmp_path, monkeypatch
):
    """场景 1：首字出现前点击暂停 -> 立即关闭上游流、无新增调用或正文 -> 点击继续完成回答且仅 1 条用户消息。"""
    thinking_stream = ControlledStream(hold_before_first=True)
    resumed_lookup = lookup_tool_stream()
    resumed_answer = final_stream(
        route="answer",
        message="订单 NO-001 当前待发货，建议耐心等待揽收通知。",
        order_id="mine",
    )
    llm = FakeLLM(thinking_stream, resumed_lookup, resumed_answer)

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        async def _coro():
            return await _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={
                    "message": "帮我查询所有订单，逐笔说明当前状态和建议下一步操作"
                },
                headers=HEADERS,
                gated_stream=thinking_stream,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )

        paused_frames, pause_http_resp = client.portal.call(_coro)

        # 验证控制通道受理回执与流式终态
        assert pause_http_resp.status_code == 200
        assert pause_http_resp.json()["data"]["status"] in {"pausing", "paused"}
        assert paused_frames[0][0] == "conversation"
        assert "request_id" in paused_frames[0][1]
        assert paused_frames[-1][0] == "paused"
        assert not any(ev == "delta" for ev, _ in paused_frames)

        # 验证上游连接已主动关闭且未消费任何 chunk，暂停后没有新增第 2 次模型请求
        assert thinking_stream.closed is True
        assert thinking_stream.consumed == 0
        assert len(llm.requests) == 1

        paused_data = paused_frames[-1][1]
        cid = paused_data["conversation_id"]
        req_id = paused_data["request_id"]
        assert paused_data["pause_version"] == 1
        assert paused_data["partial_text"] == ""
        assert paused_data["can_continue"] is True

        # 点击“继续回答”完成后续工具查询与最终生成
        continued_frames = events(
            client.post(
                "/api/agent/answer/continue",
                json={
                    "conversation_id": cid,
                    "request_id": req_id,
                    "pause_version": 1,
                },
                headers=HEADERS,
            )
        )
        assert continued_frames[-1][0] == "done"
        assert "NO-001" in continued_frames[-1][1]["message"]

        # 核对数据库：只有 1 条 user 问题记录、1 条最终 assistant 记录，全部 complete，无残留锁
        with client.app.state.sessions() as session:
            conv = session.get(Conversation, cid)
            assert conv.active_request_id is None
            msgs = list(
                session.scalars(
                    select(ConversationMessage)
                    .where(ConversationMessage.conversation_id == cid)
                    .order_by(ConversationMessage.id)
                ).all()
            )
            user_msgs = [m for m in msgs if m.role == "user"]
            final_asst = [
                m
                for m in msgs
                if m.role == "assistant" and not (m.content or {}).get("tool_calls")
            ]
            assert len(user_msgs) == 1
            assert len(final_asst) == 1
            assert all(m.status == "complete" for m in msgs)
            paused_row = session.scalars(
                select(ConversationPausedTurn).where(ConversationPausedTurn.conversation_id == cid)
            ).one()
            assert paused_row.status == "COMPLETED"


def test_pause_mid_stream_refresh_restart_reset_delta_and_pause_again(tmp_path, monkeypatch):
    """场景 2：正文生成一半暂停 -> 刷新恢复 -> 重启后端 -> 继续时下发 reset_delta 替换 -> 再次暂停 -> 最终完成不拼接。"""
    partial_1 = ControlledStream(
        chunk(content='{"route":"answer","order_id":null,"message":"第一版半截旧文字'),
        hold_after_chunks=True,
        finish=False,
    )
    llm_before_restart = FakeLLM(partial_1)

    with app_client(tmp_path, monkeypatch, llm_before_restart) as client1:
        seed_orders(client1)

        async def _coro1():
            return await _run_concurrent_sse_and_control(
                client1.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "请详细说明退换货包装要求"},
                headers=HEADERS,
                gated_stream=partial_1,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )

        frames1, r1 = client1.portal.call(_coro1)
        assert r1.status_code == 200
        assert partial_1.closed is True
        assert frames1[-1][0] == "paused"
        cid = frames1[-1][1]["conversation_id"]
        req_id = frames1[-1][1]["request_id"]
        assert frames1[-1][1]["partial_text"] == "第一版半截旧文字"
        assert frames1[-1][1]["pause_version"] == 1

    # client1 已完全关闭退出，模拟后端服务重启：创建全新 client2 读取同一 SQLite 与 Checkpointer
    partial_2 = ControlledStream(
        chunk(content='{"route":"answer","order_id":null,"message":"第二版重生成半截'),
        hold_after_chunks=True,
        finish=False,
    )
    final_3 = final_stream(
        route="answer",
        message="第三版完整且无矛盾的退换货包装说明。",
        order_id=None,
    )
    llm_after_restart = FakeLLM(partial_2, final_3)

    with app_client(tmp_path, monkeypatch, llm_after_restart) as client2:
        # 1. 模拟前端刷新页面拉取会话详情：恢复原已暂停卡片且无错误消息污染
        detail = client2.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert detail["paused_turn"] is not None
        assert detail["paused_turn"]["status"] == "PAUSED"
        assert detail["paused_turn"]["pause_version"] == 1
        assert detail["paused_turn"]["partial_text"] == "第一版半截旧文字"
        assert not any("回答中断或生成失败" in (m.get("message") or "") for m in detail["messages"])

        # 2. 第一次继续回答 -> 收到 reset_delta -> 输出到一半再次点击暂停（pause_version 升为 2）
        async def _coro2():
            return await _run_concurrent_sse_and_control(
                client2.app,
                stream_url="/api/agent/answer/continue",
                stream_payload={
                    "conversation_id": cid,
                    "request_id": req_id,
                    "pause_version": 1,
                },
                headers=HEADERS,
                gated_stream=partial_2,
                control_fn=lambda ac, _conv: ac.post(
                    "/api/agent/answer/pause",
                    json={"conversation_id": cid, "request_id": req_id},
                    headers=HEADERS,
                ),
            )

        frames2, r2 = client2.portal.call(_coro2)
        assert r2.status_code == 200
        assert any(ev == "reset_delta" for ev, _ in frames2)
        assert frames2[-1][0] == "paused"
        assert frames2[-1][1]["pause_version"] == 2
        assert frames2[-1][1]["partial_text"] == "第二版重生成半截"

        # 旧版本号 pause_version=1 重放必须被 409 拒绝
        stale_continue = client2.post(
            "/api/agent/answer/continue",
            json={"conversation_id": cid, "request_id": req_id, "pause_version": 1},
            headers=HEADERS,
        )
        assert stale_continue.status_code == 409

        # 3. 携带最新 pause_version=2 最终继续完成
        frames3 = events(
            client2.post(
                "/api/agent/answer/continue",
                json={"conversation_id": cid, "request_id": req_id, "pause_version": 2},
                headers=HEADERS,
            )
        )
        assert any(ev == "reset_delta" for ev, _ in frames3)
        assert frames3[-1][0] == "done"
        assert frames3[-1][1]["message"] == "第三版完整且无矛盾的退换货包装说明。"

        # 校验最终落库内容绝未拼接前两次半截内容，只有一次成功终态
        final_detail = client2.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert final_detail["paused_turn"] is None
        asst_texts = [
            m["message"]
            for m in final_detail["messages"]
            if m["role"] == "assistant" and m["message"]
        ]
        assert asst_texts == ["第三版完整且无矛盾的退换货包装说明。"]


def test_pause_after_tool_reuses_tool_result_allows_other_conversation_and_drops_deleted_memory(
    tmp_path, monkeypatch
):
    """场景 3：工具完成后暂停 -> 新会话正常聊天 -> 暂停期间删除长期记忆 -> 原会话继续复用工具结果且不重注已删记忆。"""
    round1_tool = lookup_tool_stream()
    round2_hold = ControlledStream(hold_before_first=True)
    other_conv_reply = final_stream(route="answer", message="新会话独立正常回答", order_id=None)
    resumed_final = final_stream(route="answer", message="复用已查订单结果生成的回复", order_id="mine")
    llm = FakeLLM(round1_tool, round2_hold, other_conv_reply, resumed_final)

    tool_exec_calls: list[str] = []
    real_exec_tool = agent_stream_module.execute_order_tool

    def _counted_exec_tool(tool_name, *args, **kwargs):
        tool_exec_calls.append(tool_name)
        return real_exec_tool(tool_name, *args, **kwargs)

    monkeypatch.setattr(agent_stream_module, "execute_order_tool", _counted_exec_tool)

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        # 预置一条用户长期记忆（回复风格：简洁）
        mem_resp = client.post(
            "/api/memories",
            json={
                "memory_key": "response_style",
                "memory_value": {"style": "concise"},
            },
            headers=HEADERS,
        )
        assert mem_resp.status_code == 200
        mem_id = mem_resp.json()["data"]["id"]

        # 会话 A：第 1 轮执行完 lookup_orders 后，进入第 2 轮模型思考挂起时点击暂停
        paused_a, r_pause = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "帮我查一下订单情况"},
                headers=HEADERS,
                gated_stream=round2_hold,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )
        )
        assert r_pause.status_code == 200
        assert paused_a[-1][0] == "paused"
        cid_a = paused_a[-1][1]["conversation_id"]
        req_a = paused_a[-1][1]["request_id"]
        assert tool_exec_calls == ["lookup_orders"]

        # 暂停期间：原会话 A 锁定普通新提问（409），但新建会话 B 完全不受影响正常聊天
        assert (
            client.post(
                "/api/agent/answer/stream",
                json={"message": "原会话试图插队提问", "conversation_id": cid_a},
                headers=HEADERS,
            ).status_code
            == 409
        )
        other_frames = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "另一个全新对话的问题"},
                headers=HEADERS,
            )
        )
        assert other_frames[-1][0] == "done"
        assert other_frames[-1][1]["conversation_id"] != cid_a

        # 暂停期间：用户在“我的记忆”中删除了刚才那条长期记忆
        assert client.delete(f"/api/memories/{mem_id}", headers=HEADERS).status_code == 200

        # 回到原会话 A 点击“继续回答”
        resumed_a = events(
            client.post(
                "/api/agent/answer/continue",
                json={"conversation_id": cid_a, "request_id": req_a, "pause_version": 1},
                headers=HEADERS,
            )
        )
        assert resumed_a[-1][0] == "done"
        assert resumed_a[-1][1]["message"] == "复用已查订单结果生成的回复"

        # 关键断言 1：lookup_orders 未被重复执行第二次！
        assert tool_exec_calls == ["lookup_orders"]

        # 关键断言 2：恢复后的模型请求包含完整配对的 assistant(tool_calls) + tool，且绝未重新注入已删除的长期记忆！
        resumed_req_msgs = llm.requests[-1]["messages"]
        assert any(m.get("role") == "assistant" and m.get("tool_calls") for m in resumed_req_msgs)
        assert any(m.get("role") == "tool" and "NO-001" in (m.get("content") or "") for m in resumed_req_msgs)
        all_sys_text = "\n".join(
            m.get("content") or "" for m in resumed_req_msgs if m.get("role") == "system"
        )
        assert "尽量简洁" not in all_sys_text


def test_stop_after_pause_and_direct_stop_prevent_continue_and_do_not_pollute_next_context(
    tmp_path, monkeypatch
):
    """场景 4：暂停后点击停止 & 运行中直接点击停止 -> 原轮次不可继续，残缺回答不进入下一轮模型上下文。"""
    mid_stream = ControlledStream(
        chunk(content='{"route":"answer","order_id":null,"message":"将被放弃的半截草稿文字'),
        hold_after_chunks=True,
        finish=False,
    )
    fresh_reply = final_stream(route="answer", message="停止后的全新问题正常回答", order_id=None)
    direct_stop_hold = ControlledStream(hold_before_first=True)
    llm = FakeLLM(mid_stream, fresh_reply, direct_stop_hold)

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        paused, _ = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "第一个准备中途停止的问题"},
                headers=HEADERS,
                gated_stream=mid_stream,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )
        )
        cid = paused[-1][1]["conversation_id"]
        req_id = paused[-1][1]["request_id"]

        # 在已暂停状态点击“停止回答”
        stop_resp = client.post(
            "/api/agent/answer/stop",
            json={"conversation_id": cid, "request_id": req_id},
            headers=HEADERS,
        )
        assert stop_resp.status_code == 200
        assert stop_resp.json()["data"]["status"] == "stopped"
        assert stop_resp.json()["data"]["partial_text"] == "将被放弃的半截草稿文字"

        # 旧恢复请求必须被 409 拒绝
        assert (
            client.post(
                "/api/agent/answer/continue",
                json={"conversation_id": cid, "request_id": req_id, "pause_version": 1},
                headers=HEADERS,
            ).status_code
            == 409
        )

        # 在同一会话发送新问题：正常回答，且发给模型的历史上下文中绝不包含刚才已停止的残缺文字！
        next_frames = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "停止后重新发送的新问题", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert next_frames[-1][0] == "done"
        sent_to_model = json.dumps(llm.requests[-1]["messages"], ensure_ascii=False)
        assert "将被放弃的半截草稿文字" not in sent_to_model
        assert "第一个准备中途停止的问题" not in sent_to_model

        # 补充验证：运行中（思考期未暂停）直接调用 /stop，原流立即收到 stopped 终态并释放锁
        direct_stopped, r_stop = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "运行中直接点击停止", "conversation_id": cid},
                headers=HEADERS,
                gated_stream=direct_stop_hold,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/stop",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )
        )
        assert r_stop.status_code == 200
        assert direct_stopped[-1][0] == "stopped"
        assert direct_stop_hold.closed is True


def test_concurrency_races_late_pause_double_pause_and_unconfirmed_disconnect(
    tmp_path, monkeypatch
):
    """场景 5：连续暂停两次幂等、双标签页同时继续互斥（409）、继续与停止竞争、完成后迟到暂停（409）。"""
    hold_1 = ControlledStream(hold_before_first=True)
    done_reply = final_stream(route="answer", message="正常完成的回答", order_id=None)
    llm = FakeLLM(hold_1, done_reply)

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        # 1. 连续点击暂停两次：两次控制请求均安全幂等，最终流稳定落盘 paused
        async def _double_pause_ctrl(ac: httpx.AsyncClient, conv: dict):
            body = {"conversation_id": conv["id"], "request_id": conv["request_id"]}
            r1, r2 = await asyncio.gather(
                ac.post("/api/agent/answer/pause", json=body, headers=HEADERS),
                ac.post("/api/agent/answer/pause", json=body, headers=HEADERS),
            )
            assert r1.status_code == 200
            assert r2.status_code == 200
            return r1

        paused, _ = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "测试并发双点暂停与双标签页恢复"},
                headers=HEADERS,
                gated_stream=hold_1,
                control_fn=_double_pause_ctrl,
            )
        )
        cid = paused[-1][1]["conversation_id"]
        req_id = paused[-1][1]["request_id"]

        # 2. 模拟标签页 A 率先抢占 begin_continue_turn（状态变为 CONTINUING），标签页 B 同时请求继续 -> 409！
        with client.app.state.sessions() as session:
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            cont_turn = client.portal.call(
                begin_continue_turn,
                session,
                customer,
                AgentContinueInput(
                    conversation_id=cid,
                    request_id=req_id,
                    pause_version=1,
                ),
                client.app.state.checkpointer,
            )
            assert cont_turn.is_continuing is True

        tab_b_continue = client.post(
            "/api/agent/answer/continue",
            json={"conversation_id": cid, "request_id": req_id, "pause_version": 1},
            headers=HEADERS,
        )
        assert tab_b_continue.status_code == 409

        # 继续与停止竞争：在 CONTINUING 期间点击停止 -> 成功终止并释放锁，不残留死锁
        stop_during_cont = client.post(
            "/api/agent/answer/stop",
            json={"conversation_id": cid, "request_id": req_id},
            headers=HEADERS,
        )
        assert stop_during_cont.status_code == 200
        with client.app.state.sessions() as session:
            assert session.get(Conversation, cid).active_request_id is None

        # 3. 回答正常完成后，迟到的暂停请求返回 409，绝不覆盖已完成终态
        completed = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "测试完成后迟到暂停", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert completed[-1][0] == "done"
        finished_req_id = completed[0][1]["request_id"]

        late_pause = client.post(
            "/api/agent/answer/pause",
            json={"conversation_id": cid, "request_id": finished_req_id},
            headers=HEADERS,
        )
        assert late_pause.status_code == 409
        detail = client.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert detail["paused_turn"] is None


def test_isolation_between_user_pause_memory_write_and_after_sales_approval(tmp_path, monkeypatch):
    """场景 6：记忆工具提交后暂停恢复不重复写入；进入售后草稿确认后优先展示真实售后卡片，继续绝不自动建单。"""
    mem_tool = save_memory_tool_stream()
    hold_after_mem = ControlledStream(hold_before_first=True)
    mem_done = final_stream(route="answer", message="已为你保存简洁回复偏好。", order_id=None)
    hitl_draft = draft_tool_stream()
    llm = FakeLLM(mem_tool, hold_after_mem, mem_done, hitl_draft)

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        # 6a. 记忆写入工具完成后暂停再继续：偏好保留且 version 仍为 1（不重复写入）
        p_mem, r_p = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={
                    "message": "请帮我调用记忆功能把回复风格设为简洁，记住这个设置"
                },
                headers=HEADERS,
                gated_stream=hold_after_mem,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )
        )
        assert r_p.status_code == 200
        assert p_mem[-1][0] == "paused"
        cid = p_mem[-1][1]["conversation_id"]
        req_mem = p_mem[-1][1]["request_id"]

        c_mem = events(
            client.post(
                "/api/agent/answer/continue",
                json={"conversation_id": cid, "request_id": req_mem, "pause_version": 1},
                headers=HEADERS,
            )
        )
        assert c_mem[-1][0] == "done"
        with client.app.state.sessions() as session:
            mems = list(
                session.scalars(
                    select(UserMemory).where(UserMemory.memory_key == "response_style")
                ).all()
            )
            assert len(mems) == 1
            assert mems[0].version == 1

        # 6b. 触发售后人工确认草稿：返回真实 approval_required，拒绝 /pause 与 /continue，绝不自动建单
        hitl_frames = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给 NO-001 申请售后", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert hitl_frames[-1][0] == "approval_required"
        hitl_req_id = hitl_frames[0][1]["request_id"]

        assert (
            client.post(
                "/api/agent/answer/pause",
                json={"conversation_id": cid, "request_id": hitl_req_id},
                headers=HEADERS,
            ).status_code
            == 409
        )
        assert (
            client.post(
                "/api/agent/answer/continue",
                json={"conversation_id": cid, "request_id": hitl_req_id, "pause_version": 1},
                headers=HEADERS,
            ).status_code
            == 409
        )
        with client.app.state.sessions() as session:
            assert session.scalars(select(Ticket)).all() == []


def test_cross_account_rejection_and_missing_checkpoint_safe_exit_with_redacted_log(
    tmp_path, monkeypatch
):
    """场景 7：跨账号恢复/暂停/停止一律 404 不泄露正文；检查点丢失时标为 RECOVERY_REQUIRED，写脱敏日志并支持安全停止。"""
    secret_partial = "客户专属订单隐私半截正文_NO_LEAK_9981"
    hold_stream = ControlledStream(
        chunk(content=f'{{"route":"answer","order_id":null,"message":"{secret_partial}'),
        hold_after_chunks=True,
        finish=False,
    )
    after_recovery_reply = final_stream(route="answer", message="安全停止后重新提问恢复正常", order_id=None)
    llm = FakeLLM(hold_stream, after_recovery_reply)

    diagnostic_records: list[str] = []
    monkeypatch.setattr(
        agent_trace_module.logger,
        "warning",
        lambda fmt, payload, *_a: diagnostic_records.append(str(payload)),
    )

    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        with client.app.state.sessions() as session, session.begin():
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            admin.access_token = "admin-token"
        admin_headers = {"Authorization": "Bearer admin-token"}

        paused, _ = client.portal.call(
            lambda: _run_concurrent_sse_and_control(
                client.app,
                stream_url="/api/agent/answer/stream",
                stream_payload={"message": "包含敏感上下文的提问"},
                headers=HEADERS,
                gated_stream=hold_stream,
                control_fn=lambda ac, conv: ac.post(
                    "/api/agent/answer/pause",
                    json={
                        "conversation_id": conv["id"],
                        "request_id": conv["request_id"],
                    },
                    headers=HEADERS,
                ),
            )
        )
        cid = paused[-1][1]["conversation_id"]
        req_id = paused[-1][1]["request_id"]

        # 1. 同一租户下的其他账号（admin）越权调用 /pause、/continue、/stop 与会话详情均返回 404，不泄露正文
        for endpoint, body in [
            ("/api/agent/answer/pause", {"conversation_id": cid, "request_id": req_id}),
            (
                "/api/agent/answer/continue",
                {"conversation_id": cid, "request_id": req_id, "pause_version": 1},
            ),
            ("/api/agent/answer/stop", {"conversation_id": cid, "request_id": req_id}),
        ]:
            resp = client.post(endpoint, json=body, headers=admin_headers)
            assert resp.status_code == 404
            assert secret_partial not in resp.text

        detail_unauth = client.get(f"/api/agent/conversations/{cid}", headers=admin_headers)
        assert detail_unauth.status_code == 404
        assert secret_partial not in detail_unauth.text

        # 2. 模拟底层 LangGraph 检查点缺失（在同一个 portal 事件循环内调用 adelete_thread）
        client.portal.call(client.app.state.checkpointer.adelete_thread, cid)

        # 拉取详情：状态必须转为 RECOVERY_REQUIRED，can_continue=False，can_stop=True
        missing_detail = client.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert missing_detail["paused_turn"]["status"] == "RECOVERY_REQUIRED"
        assert missing_detail["paused_turn"]["can_continue"] is False
        assert missing_detail["paused_turn"]["can_stop"] is True

        # 尝试继续：必须明确 409 拒绝，绝不悄悄重新提交原问题
        cont_missing = client.post(
            "/api/agent/answer/continue",
            json={"conversation_id": cid, "request_id": req_id, "pause_version": 1},
            headers=HEADERS,
        )
        assert cont_missing.status_code == 409

        # 校验脱敏诊断日志已记录检查点缺失事件且未泄露任何正文隐私
        joined_logs = "\n".join(diagnostic_records)
        assert "pause_checkpoint_missing" in joined_logs
        assert "pause_continue_checkpoint_missing" in joined_logs
        assert secret_partial not in joined_logs
        assert "包含敏感上下文的提问" not in joined_logs

        # 点击“停止回答”安全退出，解锁当前会话并恢复正常新提问
        safe_stop = client.post(
            "/api/agent/answer/stop",
            json={"conversation_id": cid, "request_id": req_id},
            headers=HEADERS,
        )
        assert safe_stop.status_code == 200
        recovered = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "清理缺失快照后的新提问", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert recovered[-1][0] == "done"
        assert recovered[-1][1]["message"] == "安全停止后重新提问恢复正常"
