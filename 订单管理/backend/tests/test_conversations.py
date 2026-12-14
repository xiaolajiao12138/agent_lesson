"""多轮会话持久化、上下文复用、用户隐私隔离、并发锁与流式中断落库的集成测试。

- **作用是什么**：
  验证 AI 客服会话（`Conversation` / `ConversationMessage`）全生命周期的数据一致性与安全性，包括：
  1. 完整一轮含工具调用的对话如何按序落库，以及后续续聊时服务端优先读取数据库历史、忽略客户端伪造 `history`；
  2. 会话列表、会话详情与续聊接口严格按用户和租户隔离（他人访问返回空列表或 404，未登录返回 401）；
  3. 某轮回答因模型异常失败时，仍保留用户原提问、标记 `interrupted` 并释放会话活跃锁以允许重试；
  4. 同一会话存在进行中的请求时，并发发起第二个请求会被 `active_request_id` 锁拦截并返回 409；
  5. 客户端流式传输中途取消时，已生成的部分回复正文会以 `interrupted` 状态持久化到数据库且释放锁。
- **类似的方法 / 替代方案**：
  1. 仅针对 `app.services.conversations` 中的 `begin_turn` / `fail_turn` 等 CRUD 函数编写数据库单元测试。
  2. 使用 `httpx.AsyncClient` + `asyncio.gather` 制造真实并发竞态来触发 409 冲突。
  3. 使用 Docker Postgres/MySQL 容器替代本地临时 SQLite 文件。
- **为什么要用这个方法**：
  1. 复用 `test_agent.py` 和 `test_agent_stream.py` 的 `app_client` / `FakeLLM` / `FakeStream` 基础设施，
     在独立 `tmp_path` SQLite 数据库上直接测试真实 HTTP 路由与数据库事务，互不污染；
  2. 对“并发锁冲突（409）”和“中途取消流保留半截正文”这类强时序场景，精准组合服务层 `begin_turn`
     与直接驱动异步生成器 `anext()`/`aclose()`，彻底规避多线程/真实网络超时测试的不稳定性（flaky test）。
"""

import asyncio
from types import SimpleNamespace

from openai import OpenAIError
from sqlalchemy import select

from app.models.conversation import Conversation, ConversationMessage
from app.models.user import User
from app.schemas.agent import AgentInput
from app.services.agent import STREAM_SYSTEM_PROMPT
from app.services.agent_stream import stream_agent_answer
from app.services.conversations import begin_turn, fail_turn
from test_agent import app_client, final_stream, seed_orders, tool_stream
from test_agent_stream import FakeLLM as StreamingLLM
from test_agent_stream import FakeStream, chunk, events

# 默认测试客户鉴权请求头常量：本文件多数用例以 customer 身份发起请求，集中定义减少重复字符串
HEADERS = {"Authorization": "Bearer customer-token"}


def test_complete_dialogue_and_tools_are_saved_and_reused(tmp_path, monkeypatch):
    """验证完整对话（含工具调用）落库结构，以及续聊时强制使用服务端历史而非客户端伪造 `history`。

    - **作用是什么**：
      1. 第 1 轮触发 `lookup_orders` 并完成回答后，查询 `/api/agent/conversations/{id}`，
         检查标题自动取首条提问、6 条消息角色严格为 `system -> user -> system -> assistant(tool_calls) ->
         tool -> assistant(最终回答)` 且状态全部为 `complete`；
      2. 第 2 轮携带相同 `conversation_id` 续聊，同时故意在请求体 `history` 里塞入伪造的助手回答
         `"客户端伪造的回答"`；
      3. 检查第 3 次发给模型的 `llm.requests[2]["messages"]` 复用的是数据库里保存的真实 JSON 回答，
         完全不包含 `"客户端伪造"` 字样，且总消息数正确累加到 9 条。
    - **类似的方法 / 替代方案**：
      直接查询数据库表 `ConversationMessage` 而不走 GET 详情接口（会漏测序列化输出格式与字段映射）。
    - **为什么要用这个方法**：
      将 HTTP 响应、详情接口返回值与 `FakeLLM` 录制的模型上下文三方交叉验证，确保前后端展示、
      数据库存储与发给大模型的上下文完全一致且防客户端篡改历史。
    """
    llm = StreamingLLM(
        tool_stream(None),
        final_stream(route="answer", message="订单 NO-001 金额为 100。", order_id="mine"),
        final_stream(route="answer", message="可以继续提问。", order_id=None),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        first = events(
            client.post("/api/agent/answer/stream", json={"message": "查询订单金额"}, headers=HEADERS)
        )
        assert first[-1][0] == "done"
        conversation_id = first[-1][1]["conversation_id"]
        detail = client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS).json()["data"]
        assert detail["title"] == "查询订单金额"
        assert [item["role"] for item in detail["messages"]] == [
            "system", "user", "system", "assistant", "tool", "assistant",
        ]
        assert all(item["status"] == "complete" for item in detail["messages"])
        assert detail["messages"][1]["message"] == "查询订单金额"
        assert detail["messages"][3]["content"]["tool_calls"][0]["function"]["name"] == "lookup_orders"
        assert detail["messages"][4]["content"]["tool_call_id"] == "call_0"
        assert detail["messages"][5]["message"] == "订单 NO-001 金额为 100。"
        # 续聊时故意传入伪造的 client history，验证服务端在存在 conversation_id 时以数据库为准
        followup = events(
            client.post(
                "/api/agent/answer/stream",
                json={
                    "message": "继续",
                    "conversation_id": conversation_id,
                    "history": [{"role": "assistant", "content": "客户端伪造的回答"}],
                },
                headers=HEADERS,
            )
        )
        assert followup[-1][0] == "done"
        assert followup[-1][1]["conversation_id"] == conversation_id
        history = llm.requests[2]["messages"]
        assert history[-3] == {
            "role": "assistant",
            "content": '{"route": "answer", "order_id": "mine", "message": "订单 NO-001 金额为 100。"}',
        }
        assert all("客户端伪造" not in str(item) for item in history)
        assert len(
            client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS)
            .json()["data"]["messages"]
        ) == 9


def test_conversations_are_private_to_user_and_tenant(tmp_path, monkeypatch):
    """验证会话数据严格按登录用户隔离：即使是管理员账号也无法偷看或续写其他客户的私人对话。

    - **作用是什么**：
      `customer` 创建一条会话后，为 `admin` 写入测试令牌并以 `admin` 身份尝试：
      1. 拉取会话列表 -> 必须为空 `[]`；
      2. 访问客户会话详情 -> 返回 404（不暴露该 ID 是否存在，防 IDOR 越权探测）；
      3. 往客户 `conversation_id` 续发消息 -> 返回 404；
      4. 未携带令牌拉取会话列表 -> 返回 401；
      5. 原 `customer` 本人拉取会话列表 -> 正常返回该会话 ID。
    - **类似的方法 / 替代方案**：
      直接对权限过滤查询函数做单元测试（容易漏掉某条 API 路由忘记调用权限过滤）。
    - **为什么要用这个方法**：
      覆盖全部三个会话相关接口（列表、详情、续聊）与三种身份（未登录、他人、本人），
      端到端堵死水平越权（IDOR）和未授权访问漏洞。
    """
    llm = StreamingLLM(final_stream(route="answer", message="你好", order_id=None))
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        first = events(
            client.post("/api/agent/answer/stream", json={"message": "你好"}, headers=HEADERS)
        )
        conversation_id = first[-1][1]["conversation_id"]
        with client.app.state.sessions() as session, session.begin():
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            admin.access_token = "admin-token"
        other = {"Authorization": "Bearer admin-token"}
        assert client.get("/api/agent/conversations", headers=other).json()["data"] == []
        assert client.get(f"/api/agent/conversations/{conversation_id}", headers=other).status_code == 404
        assert client.post(
            "/api/agent/answer/stream",
            json={"message": "接着说", "conversation_id": conversation_id},
            headers=other,
        ).status_code == 404
        assert client.get("/api/agent/conversations").status_code == 401
        assert client.get("/api/agent/conversations", headers=HEADERS).json()["data"][0]["id"] == conversation_id


def test_failed_answer_still_saves_question_and_releases_conversation(tmp_path, monkeypatch):
    """验证首轮模型失败后：用户提问已保存、异常消息标为 `interrupted`、会话解锁且可重试恢复。

    - **作用是什么**：
      第 1 轮注入 `OpenAIError`，第 2 轮配置正常回复 `"恢复成功"`，验证：
      1. 失败后会话已落库，用户原提问 `"第一次问题"` 未丢失，末尾消息状态为 `"interrupted"`；
      2. 同一 `conversation_id` 没有被死锁，用户可以立即发起 `"重试"` 并成功收到 `done`；
      3. 重试发给模型的上下文只包含干净的 `["system", "user", "system"]`，不会把上一轮失败的
         脏/中断记录塞进模型上下文干扰推理。
    - **类似的方法 / 替代方案**：
      只测单次失败不测后续重试（容易忽略 `active_request_id` 没释放或脏消息污染上下文的隐蔽缺陷）。
    - **为什么要用这个方法**：
      把“失败 -> 查库审计 -> 重试恢复 -> 检查重试 Prompt”串成闭环，验证错误恢复能力真正可用。
    """
    llm = StreamingLLM(
        FakeStream(OpenAIError("test error")),
        final_stream(route="answer", message="恢复成功", order_id=None),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        failed = events(
            client.post("/api/agent/answer/stream", json={"message": "第一次问题"}, headers=HEADERS)
        )
        assert failed[-1][0] == "error"
        conversation_id = client.get("/api/agent/conversations", headers=HEADERS).json()["data"][0]["id"]
        detail = client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS).json()["data"]
        assert detail["messages"][1]["message"] == "第一次问题"
        assert detail["messages"][-1]["status"] == "interrupted"
        response = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "重试", "conversation_id": conversation_id},
                headers=HEADERS,
            )
        )
        assert response[-1][0] == "done"
        assert [item["role"] for item in llm.requests[1]["messages"]] == [
            "system", "user", "system",
        ]


def test_second_pending_request_is_rejected(tmp_path, monkeypatch):
    """验证同一会话已有未完成请求时，并发发起第二个提问会被拒绝并返回 HTTP 409 冲突。

    - **作用是什么**：
      先正常创建一条会话，随后直接调用 `begin_turn(...)` 在数据库中为该会话开启一个尚未结束的
      活跃轮次（占用 `active_request_id` 锁），趁锁未释放时通过 HTTP 再发一条 `"并发提问"`，
      断言接口返回 409，最后调用 `fail_turn` 清理锁状态。
    - **类似的方法 / 替代方案**：
      用多线程或 `asyncio.Event` 卡住第一个 HTTP 流请求，同时开第二个线程发请求（线程调度与
      SQLite 锁超时容易引起偶发抖动）。
    - **为什么要用这个方法**：
      通过显式调用 `begin_turn` 确定性地把数据库置于“已有进行中请求”的中间态，无需依赖
      多线程时序竞争，100% 稳定复现并发冲突分支。
    """
    llm = StreamingLLM(final_stream(route="answer", message="你好", order_id=None))
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        first = events(
            client.post("/api/agent/answer/stream", json={"message": "你好"}, headers=HEADERS)
        )
        conversation_id = first[-1][1]["conversation_id"]
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            # 确定性构造“上一轮仍在生成中”的数据库锁定状态
            turn = begin_turn(
                session,
                user,
                AgentInput(message="未完成的问题", conversation_id=conversation_id),
                STREAM_SYSTEM_PROMPT,
            )
            conflict = client.post(
                "/api/agent/answer/stream",
                json={"message": "并发提问", "conversation_id": conversation_id},
                headers=HEADERS,
            )
            assert conflict.status_code == 409
            fail_turn(session, turn)


def test_cancelled_stream_keeps_partial_text_in_database(tmp_path, monkeypatch):
    """验证用户在流式生成半途中取消连接时，已生成的局部正文会落库为 `interrupted` 且释放会话锁。

    - **作用是什么**：
      开启一个真实数据库轮次 `turn` 后，直接调用 `stream_agent_answer` 异步生成器，通过 `anext()`
      读取 `conversation`、`status` 和第 1 段正文 `"已生成一部分"` 后立刻调用 `await generator.aclose()`
      中止流（第 2 段 `"未读取"` 不再消费）。随后查表断言：
      1. 最新一条消息保留了 `"已生成一部分"` 且状态为 `"interrupted"`；
      2. 会话表 `active_request_id` 已清空为 `None`，避免用户以后无法继续对话。
    - **类似的方法 / 替代方案**：
      用真实 `uvicorn` + `httpx.AsyncClient` 在读取几字节后强制 `close()` TCP 连接（连接关闭信号
      传播到 ASGI 应用存在竞态，极易偶发失败）。
    - **为什么要用这个方法**：
      `await generator.aclose()` 会在生成器暂停处精确抛出 `GeneratorExit`，完美模拟 FastAPI/Starlette
      在客户端断连时关闭流式响应生成器的底层机制，能以确定性方式验证 `try ... finally` 的落库与解锁逻辑。
    """
    llm = StreamingLLM()
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            payload = AgentInput(message="流式中断问题")
            turn = begin_turn(session, user, payload, STREAM_SYSTEM_PROMPT)
            stream = FakeStream(chunk('{"route":"answer","order_id":null}\n已生成一部分'), chunk("未读取"))

            async def connected():
                return False

            request = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        llm_client=StreamingLLM(stream),
                        settings=SimpleNamespace(openai_model="test"),
                    )
                ),
                is_disconnected=connected,
            )

            async def cancel():
                generator = stream_agent_answer(payload, request, session, user, turn)
                assert "conversation" in await anext(generator)
                assert "status" in await anext(generator)
                assert "已生成一部分" in await anext(generator)
                # 在消费完首段正文后立刻关闭异步生成器，模拟用户点击“停止生成”或关闭页面
                await generator.aclose()

            asyncio.run(cancel())
            row = session.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == turn.conversation_id)
                .order_by(ConversationMessage.id.desc())
            ).first()
            assert row.message == "已生成一部分"
            assert row.status == "interrupted"
            assert session.get(Conversation, turn.conversation_id).active_request_id is None
