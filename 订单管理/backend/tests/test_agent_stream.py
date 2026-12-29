"""AI 流式问答（SSE）协议、工具调用编排与异常中断处理的集成测试，同时提供可复用的 FakeLLM/FakeStream 测试桩。

- **作用是什么**：
  全面验证 `/api/agent/answer/stream` 接口和底层 `stream_agent_answer` 异步生成器在真实
  FastAPI 路由 + SQLite 数据库环境下的端到端行为，包括：
  1. 显式“人工”意图直通转人工（零模型调用）；
  2. 首行 JSON 元信息隐藏与正文 `delta` 增量推送、JSON Mode 增量解析与入库一致性；
  3. 工单工具调用后的二次推理、无工具调用的追问续聊、模型宕机时订单查询兜底降级；
  4. 分片到达的 `tool_calls` 参数拼接；
  5. 非法元信息拦截、流中途网络异常、`finish_reason="length"` 截断保护；
  6. 真正的流式边产出边消费特性与客户端取消时释放上游模型流资源。
- **类似的方法 / 替代方案**：
  1. 用 `unittest.mock.MagicMock` / `AsyncMock` 模拟 OpenAI SDK 的 `chat.completions.create` 与异步迭代器。
  2. 用 `respx` 或 `pytest-httpserver` 在 HTTP 层拦截 OpenAI 的 SSE 原始字节流。
  3. 调用真实大模型 API 做端到端测试（或录制/回放工具 `vcrpy`）。
- **为什么要用这个方法**：
  1. **零费用且 100% 确定性**：真实大模型输出具有随机性、耗费 Token 且受网络波动影响，
     无法稳定复现“第 2 个分片刚好把工具参数从中间切断”或“半路抛出 `OpenAIError`”等边界。
  2. **手写轻量 Fake 对象优于过度 Mock**：`FakeStream` 与 `FakeLLM` 真实实现了异步上下文管理器
     （`__aenter__`/`__aexit__`）与异步迭代器（`__aiter__`）协议，既比层层嵌套的 `MagicMock`
     更易懂，又能精确观测 `consumed`（消费进度）与 `closed`（是否关闭释放）等真实协议状态。
  3. **独立临时 SQLite 文件（`tmp_path`）**：每个测试使用专属文件库，既避免了用例间数据污染，
     又比 `:memory:` 内存库更贴近真实文件数据库的多连接/事务行为。
"""

import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from langgraph.graph import END
from openai import OpenAIError
from sqlalchemy import select

from app.core.config import Settings
from app.main import create_app
from app.models.conversation import Conversation, ConversationMessage
from app.models.order import Order
from app.models.user import User
from app.schemas.agent import AgentGraphState, AgentInput, AgentResult
from app.services.agent import MAX_AGENT_TURNS, STREAM_SYSTEM_PROMPT
from app.services.agent_stream import stream_agent_answer
from app.services.conversations import begin_turn


def chunk(content=None, tool_calls=None, finish_reason=None):
    """构造一个与 OpenAI SDK `ChatCompletionChunk` 结构兼容的最小分片对象。

    - **作用是什么**：
      模拟流式响应中的单个分片（`chunk.choices[0].delta.content` / `tool_calls` 与 `finish_reason`）。
    - **类似的方法 / 替代方案**：
      直接实例化 OpenAI SDK 的 Pydantic 类 `ChatCompletionChunk(...)`（需要填大量必填字段如
      `id`、`created`、`model`、`object`），或使用 `MagicMock`。
    - **为什么要用这个方法**：
      `types.SimpleNamespace` 只需声明被测代码实际访问的属性，构造极简且不会像 `MagicMock`
      那样在拼错属性名时静默自动生成子 Mock 掩盖 Bug。
    """
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])


def tool_part(arguments, name=None, call_id=None):
    """构造单个流式 `tool_calls` 增量分片，用于模拟工具名和 JSON 参数分多次到达。

    - **作用是什么**：
      按 OpenAI 流式工具调用协议生成 `index=0` 的工具调用分片，支持首片带 `name`/`id`、
      后续分片只带 `arguments` 残片的真实协议形态。
    - **类似的方法 / 替代方案**：
      使用 `openai.types.chat.chat_completion_chunk.ChoiceDeltaToolCall` 或普通字典（若业务层按属性访问则不兼容）。
    - **为什么要用这个方法**：
      用极少的样板代码精确复现大模型把一个 JSON 参数拆成多个网络分片发送的场景。
    """
    return SimpleNamespace(
        index=0, id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class FakeStream:
    """模拟 OpenAI 异步流式响应对象（同时支持 `async with` 和 `async for`）。

    - **作用是什么**：
      充当大模型流式响应的测试替身（Fake）。按序产出传入的 `chunks`；如果某个元素是 `Exception`
      实例，则在迭代到该位置时立即抛出（故障注入）；迭代结束后若 `finish=True` 则自动补发
      `finish_reason="tool_calls"` 或 `"stop"`；同时记录已消费分片数 `consumed` 与关闭标记 `closed`。
    - **类似的方法 / 替代方案**：
      1. 使用 `AsyncMock` 配置 `__aenter__`/`__aexit__`/`__aiter__`（写法晦涩且难追踪消费进度）。
      2. 编写简单的 `async def` 生成器函数（无法模拟 `async with` 协议及记录 `closed` 状态）。
    - **为什么要用这个方法**：
      后端代码依赖 `async with` 确保流异常或取消时及时关闭连接；`FakeStream` 能真实覆盖
      上下文管理与逐片产出机制，并支持断言“只消费了 1 片就提前取消且流被正确关闭”。
    """

    def __init__(self, *chunks, finish=True):
        self.chunks = chunks
        self.consumed = 0
        self.closed = False
        self.finish = finish

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_args):
        self.closed = True

    def __aiter__(self):
        return self.iterate()

    async def iterate(self):
        has_tools = False
        for item in self.chunks:
            self.consumed += 1
            if isinstance(item, Exception):
                raise item
            has_tools = has_tools or bool(item.choices[0].delta.tool_calls)
            yield item
        if self.finish:
            yield chunk(finish_reason="tool_calls" if has_tools else "stop")


class FakeLLM:
    """模拟 `AsyncOpenAI` 客户端的测试桩，按轮次依次返回预设的 `FakeStream` 并录制所有请求参数。

    - **作用是什么**：
      替代真实的 `AsyncOpenAI` 实例，模拟 `client.chat.completions.create(stream=True, ...)`
      多轮调用，并用 `copy.deepcopy(kwargs)` 录制每一轮发给大模型的完整入参（`messages`、`tools`、
      `response_format` 等），供测试断言后端发出的提示词和协议字段是否正确。
    - **类似的方法 / 替代方案**：
      1. 使用 `unittest.mock.AsyncMock(side_effect=[stream1, stream2])`（直接引用可变 `messages`
         列表，后续轮次 `append` 会污染前几轮记录到的 `call_args`）。
      2. 使用 HTTP 级拦截工具（`respx`）伪造 OpenAI REST 接口。
    - **为什么要用这个方法**：
      `copy.deepcopy(kwargs)` 解决了多轮对话中 `messages` 列表原地修改导致的历史快照失真问题，
      同时强制断言 `kwargs["stream"] is True`，确保流式路径绝不会退化为非流式调用。
    """

    def __init__(self, *streams):
        self.streams = iter(streams)
        self.requests = []
        self.chat = SimpleNamespace(completions=self)

    async def create(self, **kwargs):
        assert kwargs["stream"] is True
        self.requests.append(copy.deepcopy(kwargs))
        return next(self.streams)

    async def close(self):
        pass


def client_for(tmp_path, monkeypatch, llm):
    """创建注入了 `FakeLLM` 和独立临时 SQLite 数据库的 FastAPI `TestClient`。

    - **作用是什么**：
      使用 `monkeypatch.setattr` 替换 `app.main.create_async_openai_client`，将外部大模型客户端
      替换为内存桩 `llm`，同时把数据库指向 `tmp_path / 'stream.db'`，返回完整的 `TestClient`。
    - **类似的方法 / 替代方案**：
      1. 使用 FastAPI 的 `app.dependency_overrides` 覆盖依赖（适用于 `Depends(...)` 注入，
         但本项目的 `llm_client` 是在 `lifespan` 中挂载到 `app.state` 的）。
      2. 使用 `@unittest.mock.patch("app.main.create_async_openai_client")` 装饰器。
    - **为什么要用这个方法**：
      `monkeypatch.setattr` 在测试结束后会自动还原模块函数，且作为普通辅助函数可以按每个用例
      的需要灵活传入不同编排的 `FakeLLM` 实例。
    """
    import app.main as main_module
    monkeypatch.setattr(main_module, "create_async_openai_client", lambda _settings: llm)
    return TestClient(create_app(Settings(
        database_url=f"sqlite:///{(tmp_path / 'stream.db').as_posix()}",
        openai_api_key="test-key", openai_model="fake-stream",
    )))


def seed(client):
    """在临时测试库中为默认 `customer` 账号设置固定测试令牌并预置一条属于该客户的订单。

    - **作用是什么**：
      跳过繁琐的登录与下单接口，直接通过 SQLAlchemy 会话写入固定 `access_token="token"` 和
      订单 `NO-001`（`id="mine"`），让流式问答测试可以直接带 Bearer Token 发起查询。
    - **类似的方法 / 替代方案**：
      1. 先调用 `/api/auth/login` 和订单创建接口走完整业务流（前置步骤长且耦合其他路由）。
      2. 使用 Factory Boy 等测试数据工厂库生成 ORM 记录。
    - **为什么要用这个方法**：
      测试前置数据越轻量、越直接，测试失败时越容易把原因锁定在被测的流式问答接口本身。
    """
    with client.app.state.sessions() as session, session.begin():
        user = session.scalars(select(User).where(User.username == "customer")).one()
        user.access_token = "token"
        session.add(Order(
            id="mine", order="NO-001", username="customer", role="customer", money="100",
            status="paid", created_at="2026-12-04T00:00:00Z",
        ))


def request_stream(client):
    """向 `/api/agent/answer/stream` 发送一条标准的已鉴权订单查询流式请求。

    - **作用是什么**：
      复用高频的默认请求载荷与鉴权头，减少多个测试用例中的重复样板代码。
    - **类似的方法 / 替代方案**：
      在每个测试函数中手写完整的 `client.post(...)` 调用。
    - **为什么要用这个方法**：
      让不需要自定义问题文本的测试用例把注意力集中在 `FakeStream` 编排和协议断言上。
    """
    return client.post(
        "/api/agent/answer/stream", json={"message": "查询订单", "history": []},
        headers={"Authorization": "Bearer token"},
    )


def events(response):
    """解析 SSE（Server-Sent Events）响应文本，返回 `(事件名, JSON 数据字典)` 列表。

    - **作用是什么**：
      先断言 HTTP 状态码为 200 且响应头 `Content-Type` 以 `text/event-stream` 开头，再按 SSE
      规范的空行分隔符 `\\n\\n` 拆帧，提取每帧的 `event: <name>` 和 `data: <json>`。
    - **类似的方法 / 替代方案**：
      引入第三方 SSE 客户端库（如 `httpx-sse`、`sseclient-py`）解析响应流。
    - **为什么要用这个方法**：
      零外部依赖、逻辑透明，同时把状态码与 `text/event-stream` 协议头校验收口到一处，
      保证所有调用它的测试都不会漏检 SSE 响应格式。
    """
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        (frame.splitlines()[0][7:], json.loads(frame.splitlines()[1][6:]))
        for frame in response.text.strip().split("\n\n")
    ]


def test_explicit_handoff_finishes_without_model(tmp_path, monkeypatch):
    """验证用户明确输入“人工”时直接触发转人工短路路径，不消耗大模型调用。

    - **作用是什么**：
      传入空的 `FakeLLM()`（没有任何预设流，若代码尝试调用大模型会直接抛 `StopIteration`），
      验证消息 `"人工"` 会在服务端被规则直接拦截并返回 `route="transfer"` 的 `done` 事件与合法 `conversation_id`。
    - **类似的方法 / 替代方案**：
      对意图识别函数做纯单元测试（无法验证 SSE 协议封包及会话落库是否完整）。
    - **为什么要用这个方法**：
      端到端经由 `/api/agent/answer/stream` 验证，可确保短路路径既没有触发 `llm.requests`，
      又完整走通了会话创建与 SSE 结束帧协议。
    """
    llm = FakeLLM()
    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        received = events(client.post(
            "/api/agent/answer/stream",
            json={"message": "人工", "history": []},
            headers={"Authorization": "Bearer token"},
        ))
    assert not llm.requests
    assert received[-1][0] == "done"
    assert received[-1][1]["route"] == "transfer"
    assert received[-1][1]["conversation_id"]


def test_stream_hides_metadata_and_yields_text_deltas(tmp_path, monkeypatch):
    """验证流式输出会隐藏首行 JSON 元信息，仅将后续正文通过 `delta` 增量推送，并在结束时关闭流。

    - **作用是什么**：
      构造故意把首行 JSON 元信息从 `{"rou` 处劈开的 `FakeStream`，验证：
      1. 拼接所有 `delta` 事件后只包含纯中文正文，绝不泄漏 `{"route":...}` 给前端；
      2. 最终 `done` 事件准确携带解析出的 `route`、`order_id`、`message` 和 `conversation_id`；
      3. `stream.closed` 为 `True`，确认底层异步流已正常关闭释放。
    - **类似的方法 / 替代方案**：
      只测试元信息和正文分别位于独立分片的理想情况（容易掩盖跨分片换行边界解析 Bug）。
    - **为什么要用这个方法**：
      故意把 JSON 键名与首行正文混切在不同分片中，才能真实检验流式缓冲与行分隔解析器的健壮性。
    """
    stream = FakeStream(
        chunk('{"rou'), chunk('te":"answer","order_id":null}\n你好'), chunk("，可以帮你查询订单。")
    )
    with client_for(tmp_path, monkeypatch, FakeLLM(stream)) as client:
        seed(client)
        received = events(request_stream(client))
    assert "".join(data["content"] for name, data in received if name == "delta") == "你好，可以帮你查询订单。"
    assert received[-1][0] == "done"
    assert {key: received[-1][1][key] for key in ("route", "order_id", "message")} == {
        "route": "answer", "order_id": None, "message": "你好，可以帮你查询订单。"
    }
    assert received[-1][1]["conversation_id"]
    assert stream.closed


# 参数化覆盖工单工具调用后，第二轮模型既可能严格遵守 JSON 输出，也可能偶尔直接输出纯文本的两种情况
@pytest.mark.parametrize("reply", [
    "您当前已通过的工单有 2 个：\n请查看工单列表。",
    '{"route":"answer","order_id":null,"message":"工单查询完成。"}',
])
def test_ticket_tool_finishes_with_json_or_plain_text(tmp_path, monkeypatch, reply):
    """验证调用工单查询工具后，无论模型二轮回复 JSON 还是纯文本都能正常完成对话。

    - **作用是什么**：
      模拟第 1 轮模型触发 `approve_tickets` 工具调用、第 2 轮模型分两片吐出回复的完整流程，验证：
      1. 二轮请求不再传递 `tools` 且开启了 `response_format={"type": "json_object"}`；
      2. SSE 过程中向前端发送了 `("status", {"message": "正在查询工单"})` 进度提示；
      3. 无论模型实际输出 JSON 还是退化成纯文本，最终 `done` 事件都能提取出正确正文且 `order_id` 为 `None`。
    - **类似的方法 / 替代方案**：
      拆成两个几乎一模一样的测试函数分别测试纯文本与 JSON 两种返回。
    - **为什么要用这个方法**：
      `@pytest.mark.parametrize` 共享同一套工具调用编排，只切换最终输出形态，既消除重复代码，
      又明确记录了系统对模型非标准纯文本回复的容错契约。
    """
    llm = FakeLLM(
        FakeStream(chunk(tool_calls=[tool_part('{"ticket_ref":null}', "approve_tickets", "call-ticket")])),
        FakeStream(chunk(reply[:4]), chunk(reply[4:])),
    )
    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        received = events(client.post(
            "/api/agent/answer/stream",
            json={"message": "查询我已通过的工单", "history": []},
            headers={"Authorization": "Bearer token"},
        ))
    assert "tools" not in llm.requests[1]
    assert llm.requests[1]["response_format"] == {"type": "json_object"}
    assert ("status", {"message": "正在查询工单"}) in received
    assert received[-1][0] == "done"
    expected = json.loads(reply)["message"] if reply.startswith("{") else reply
    assert received[-1][1]["message"] == expected
    assert received[-1][1]["order_id"] is None


def test_followup_ticket_query_without_tool_call_still_succeeds(tmp_path, monkeypatch):
    """验证同一会话中第二次追问工单时，即使模型未再次调用工具也能以纯文本正常作答。

    - **作用是什么**：
      先在同一 `conversation_id` 下完成首轮带工具调用的工单查询，再发起第二轮追问，
      而第二轮模型直接根据上下文输出纯文本回答（不触发 `tool_calls`、也不输出 JSON 包装）。
      验证后端不会误判格式错误，依然正常返回 `done` 和完整中文回复。
    - **类似的方法 / 替代方案**：
      直接在数据库预置历史消息后仅测第二轮请求（容易遗漏首轮真实落库格式与二轮读取之间的联动）。
    - **为什么要用这个方法**：
      连续执行两轮真实 HTTP 请求，完整覆盖“首轮落库 -> 携带 `conversation_id` 续聊 ->
      模型直接复用上下文作答”的真实用户多轮体验。
    """
    llm = FakeLLM(
        FakeStream(chunk(tool_calls=[tool_part('{"ticket_ref":null}', "approve_tickets", "call-1")])),
        FakeStream(chunk('{"route":"answer","order_id":null,"message":"您有 1 个已驳回工单。"}')),
        FakeStream(chunk("您当前有 1 个已驳回的工单：\n1. 工单 TKT-001 — 状态：已驳回")),
    )
    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        first = events(client.post(
            "/api/agent/answer/stream",
            json={"message": "我有哪些已驳回的工单", "history": []},
            headers={"Authorization": "Bearer token"},
        ))
        assert first[-1][0] == "done"
        cid = first[-1][1]["conversation_id"]
        second = events(client.post(
            "/api/agent/answer/stream",
            json={"message": "我有哪些已驳回的工单", "conversation_id": cid},
            headers={"Authorization": "Bearer token"},
        ))
    assert second[-1][0] == "done"
    assert second[-1][1]["route"] == "answer"
    assert second[-1][1]["order_id"] is None
    assert "已驳回的工单" in second[-1][1]["message"]


def test_json_mode_stream_yields_message_without_showing_json(tmp_path, monkeypatch):
    """验证 JSON Mode 流式输出时实时增量解码 `message` 字段、不暴露 JSON 壳且持久化结果一致。

    - **作用是什么**：
      模拟模型直接以单行 JSON 对象分三片流式返回（其中包含转义换行 `\\n`），验证：
      1. 所有 `delta` 拼接后正好是解码后的 `"你好\n订单咨询"`，前端完全看不到花括号和键名；
      2. 查询会话详情接口 `/api/agent/conversations/{cid}`，确认落库的最终消息文本与状态
         `complete` 同前端收到的完全一致。
    - **类似的方法 / 替代方案**：
      只测 `partial_message` 单元测试（见 `test_json_stream.py`），不测与 SSE 及数据库入库的集成。
    - **为什么要用这个方法**：
      单元测试只能保证解析函数本身正确，此处做端到端集成测试才能验证流式推送、转义解码和
      会话表持久化三者之间严丝合缝。
    """
    stream = FakeStream(
        chunk('{"route":"answer","message":"你好'),
        chunk('\\n订单咨询'),
        chunk('","order_id":null}'),
    )
    with client_for(tmp_path, monkeypatch, FakeLLM(stream)) as client:
        seed(client)
        received = events(request_stream(client))
        text = "".join(data["content"] for name, data in received if name == "delta")
        assert text == "你好\n订单咨询"
        assert received[-1][0] == "done"
        cid = received[-1][1]["conversation_id"]
        detail = client.get(
            f"/api/agent/conversations/{cid}", headers={"Authorization": "Bearer token"},
        ).json()["data"]
        assert detail["messages"][-1]["message"] == text
        assert detail["messages"][-1]["status"] == "complete"


def test_order_list_still_returns_when_model_fails(tmp_path, monkeypatch):
    """验证当用户明确查询自己的订单列表且大模型接口故障时，系统能够优雅降级返回真实订单数据。

    - **作用是什么**：
      向 `FakeStream` 注入 `OpenAIError("unavailable")` 模拟大模型服务不可用，验证当用户提问
      `"查询我的订单"` 时，后端不会直接报错中断，而是降级查询数据库并直接返回包含 `"NO-001｜待发货"`
      的 `done` 事件。
    - **类似的方法 / 替代方案**：
      对降级查询分支单独写函数级单元测试。
    - **为什么要用这个方法**：
      通过真实 HTTP SSE 路径配合故障注入，直接验证“模型挂了但核心订单查询仍可用”的韧性保障。
    """
    with client_for(tmp_path, monkeypatch, FakeLLM(FakeStream(OpenAIError("unavailable")))) as client:
        seed(client)
        response = client.post(
            "/api/agent/answer/stream",
            json={"message": "查询我的订单"},
            headers={"Authorization": "Bearer token"},
        )
        name, data = events(response)[-1]
    assert name == "done"
    assert "NO-001｜待发货" in data["message"]


def test_fragmented_tool_arguments_survive_the_next_model_turn(tmp_path, monkeypatch):
    """验证流式分片到达的 `tool_calls` JSON 参数能正确拼接执行，并按 OpenAI 协议回传给下一轮模型。

    - **作用是什么**：
      把 `{"order_ref":"NO-001"}` 拆成 `'{"order_'` 与 `'ref":"NO-001"}'` 两个分片发送，验证：
      1. 后端能完整拼接工具参数并查出属于当前用户的订单 `mine`；
      2. 第 2 轮发给模型的 `messages` 严格遵循 `system -> user -> system -> assistant -> tool` 角色序列，
         且 `tool` 消息的 `tool_call_id` 与首轮 `call_1` 精确匹配；
      3. 首轮与末轮两个上游流均已被正确关闭（`first.closed and final.closed`）。
    - **类似的方法 / 替代方案**：
      把完整工具参数塞进单个分片发送（无法测出参数累加器拼接遗漏或覆盖的 Bug）。
    - **为什么要用这个方法**：
      真实大模型（如 Qwen/OpenAI）流式返回函数调用时几乎总是逐字符/逐词发送 `arguments`，
      必须在测试中模拟分片到达并检查二轮请求快照 `llm.requests[1]`。
    """
    first = FakeStream(
        chunk(tool_calls=[tool_part('{"order_', "lookup_orders", "call_1")]),
        chunk(tool_calls=[tool_part('ref":"NO-001"}')]),
    )
    final = FakeStream(chunk('{"route":"transfer","order_id":"mine"}\n无法核实发货状态，可以转人工。'))
    llm = FakeLLM(first, final)
    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        received = events(request_stream(client))
    assert received[-1][1]["order_id"] == "mine"
    assert "response_format" not in llm.requests[0]
    messages = llm.requests[1]["messages"]
    assert [item["role"] for item in messages] == ["system", "user", "system", "assistant", "tool"]
    assert messages[-1]["tool_call_id"] == "call_1"
    assert json.loads(messages[-1]["content"])["orders"][0]["id"] == "mine"
    assert first.closed and final.closed


# 参数化覆盖两类危险或畸形的首行元信息：
# 1. 模型幻觉/越权引用了未核验或他人订单 ID；
# 2. 模型根本没按约定输出 JSON 元信息头。
@pytest.mark.parametrize("content", [
    '{"route":"answer","order_id":"another-users-order"}\n不应显示这段内容。',
    "不是约定的元信息\n不应显示这段内容。",
])
def test_bad_metadata_never_becomes_an_answer_card(tmp_path, monkeypatch, content):
    """验证首行元信息非法或引用未核验订单时，必须终止于 `error` 且严禁提前泄漏任何正文 `delta`。

    - **作用是什么**：
      确认安全兜底策略生效：在首行元信息校验通过前，后端绝不向下游吐出正文 `delta`，也绝不发出
      `done` 事件，而是统一返回 `error` 事件，防止越权订单信息或失控幻觉内容渲染成前端卡片。
    - **类似的方法 / 替代方案**：
      分别为“非法 order_id”和“非 JSON 元信息”各写一个测试函数。
    - **为什么要用这个方法**：
      两类故障的期望行为完全一致（无 `delta`、无 `done`、以 `error` 结尾），使用参数化能
      清晰呈现安全护栏覆盖的全部畸形输入集合。
    """
    with client_for(tmp_path, monkeypatch, FakeLLM(FakeStream(chunk(content)))) as client:
        seed(client)
        received = events(request_stream(client))
    assert received[-1][0] == "error"
    assert not any(name in {"delta", "done"} for name, _ in received)


def test_interrupted_stream_has_error_and_no_done(tmp_path, monkeypatch):
    """验证流式输出半途发生 `OpenAIError` 时，已输出部分 `delta` 后以 `error` 结束、无 `done` 且释放流。

    - **作用是什么**：
      模拟模型在吐出 `"部分回答"` 后连接突然中断，验证后端会发出 `error` 事件告知前端异常，
      不会伪造 `done` 事件误导前端以为回答完整，且在 `finally`/`async with` 中关闭上游流。
    - **类似的方法 / 替代方案**：
      用 `respx` 模拟 HTTP 分块传输中途断开连接（配置复杂且易受底层 HTTP 库缓冲影响）。
    - **为什么要用这个方法**：
      `FakeStream` 支持在分片序列中直接插入 `OpenAIError` 实例，一行代码即可在精确时间点触发
      半途断流，稳定复现生产环境中的上游超时/断连故障。
    """
    stream = FakeStream(
        chunk('{"route":"answer","order_id":null}\n部分回答'), OpenAIError("test interruption")
    )
    with client_for(tmp_path, monkeypatch, FakeLLM(stream)) as client:
        seed(client)
        received = events(request_stream(client))
    assert any(name == "delta" for name, _ in received)
    assert received[-1][0] == "error"
    assert not any(name == "done" for name, _ in received)
    assert stream.closed


def test_model_token_limit_does_not_complete_a_partial_answer(tmp_path, monkeypatch):
    """验证模型因触发 `finish_reason="length"`（Token 上限截断）而停止时不会被当成完整回答。

    - **作用是什么**：
      构造 `finish=False` 且显式下发 `finish_reason="length"` 的流，验证后端能识别模型截断信号，
      发出 `error` 而不是 `done`，防止把被拦腰截断的半句回答误标为已完成。
    - **类似的方法 / 替代方案**：
      在真实模型请求中把 `max_tokens` 设极小（产生费用且不同模型截断行为不一致）。
    - **为什么要用这个方法**：
      通过 `FakeStream(..., finish=False)` 精准控制结束原因为 `"length"`，可靠测试流式状态机
      对非 `"stop"` 结束原因的保护逻辑。
    """
    stream = FakeStream(
        chunk('{"route":"answer","order_id":null}\n只有半段'),
        chunk(finish_reason="length"),
        finish=False,
    )
    with client_for(tmp_path, monkeypatch, FakeLLM(stream)) as client:
        seed(client)
        received = events(request_stream(client))
    assert received[-1][0] == "error"
    assert not any(name == "done" for name, _ in received)


def test_generator_yields_before_model_finishes_and_closes_on_cancel():
    """直接驱动异步生成器，验证“边生成边推送”的真流式特性以及取消时立即关闭上游流。

    - **作用是什么**：
      绕过会把整个响应体缓冲完才返回的同步 `TestClient.post()`，直接调用 `stream_agent_answer`
      异步生成器并使用 `anext()` 逐帧拉取：
      1. 拉出第 1 条 `status` 和包含 `"第一段"` 的 `delta` 后，立即断言 `stream.consumed == 1`
         （证明后端没有等整个模型输出完才吐第一批字，而是真正的流式转发）；
      2. 随即调用 `await generator.aclose()` 模拟前端中途取消/断开连接，断言 `stream.closed` 为 `True`。
    - **类似的方法 / 替代方案**：
      1. 使用 `httpx.AsyncClient` + `client.stream("POST", ...)` 配合 `pytest-asyncio` 边读边取消。
      2. 使用 `TestClient.stream("POST", ...)`（Starlette 同步测试客户端仍可能在事件循环调度上难以精确断言单分片消费数）。
    - **为什么要用这个方法**：
      `TestClient.post()` 会一次性消费完整响应，根本测不出“是不是假流式（攒完再发）”。直接用
      `asyncio.run` + `anext()` + `aclose()` 配合 `SimpleNamespace` 伪造最小 `request` 对象，
      可以精确到单个 chunk 级别验证真流式消费和取消清理，且无需引入额外异步测试插件。
    """
    stream = FakeStream(
        chunk('{"route":"answer","order_id":null}\n第一段'), chunk("第二段")
    )
    llm = FakeLLM(stream)

    async def is_disconnected():
        return False

    # 构造仅包含 stream_agent_answer 所需属性的最小 Request 替身对象
    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(llm_client=llm, settings=SimpleNamespace(openai_model="test"))),
        is_disconnected=is_disconnected,
    )

    async def scenario():
        generator = stream_agent_answer(AgentInput(message="你好"), request, None, None)
        assert "event: status" in await anext(generator)
        assert "第一段" in await anext(generator)
        # 关键断言：此时只消费了第 1 个模型分片，第 2 个分片尚未读取，证明确实是边产出边推送
        assert stream.consumed == 1
        # 模拟客户端主动取消流，确认上游 FakeStream 的 __aexit__ 被正确触发
        await generator.aclose()
        assert stream.closed

    asyncio.run(scenario())


def test_build_agent_graph_wires_model_and_tools_conditional_loop():
    """验证 LangGraph 状态图编译拓扑与 `model ↔ tools` 条件边路由闭环。

    - **作用是什么**：
      1. 校验 `route_after_model` 与 `route_after_tools` 在有工具调用、无工具调用、达到最大轮数、
         客户端断线四种状态下的路由目标；
      2. 校验 `build_agent_graph` 编译出的状态图包含 `"model"` 与 `"tools"` 两个业务节点，
         并能真实驱动“首轮调工具 -> 执行工具节点 -> 二轮产出最终结果 -> END”的完整闭环。
    """
    from app.services.agent_stream import build_agent_graph, route_after_model, route_after_tools

    assert route_after_model({"rounds": 1, "tool_calls": [{"id": "call_1"}]}) == "tools"
    assert route_after_model({"rounds": MAX_AGENT_TURNS, "tool_calls": [{"id": "call_4"}]}) == END
    assert route_after_model({"rounds": 1, "tool_calls": []}) == END
    assert (
        route_after_model({"rounds": 1, "disconnected": True, "tool_calls": [{"id": "call_1"}]})
        == END
    )
    assert route_after_tools({"answering_tickets": False}) == "model"
    assert route_after_tools({"disconnected": True}) == END

    trace: list[str] = []

    async def fake_model_node(state: AgentGraphState) -> AgentGraphState:
        rounds = state.get("rounds", 0) + 1
        trace.append(f"model:{rounds}")
        if rounds == 1:
            return {"rounds": rounds, "tool_calls": [{"id": "call_1"}]}
        return {
            "rounds": rounds,
            "tool_calls": [],
            "result": AgentResult(route="answer", order_id=None, message="完成"),
        }

    async def fake_tool_node(_state: AgentGraphState) -> AgentGraphState:
        trace.append("tools")
        return {"tool_calls": [], "answering_tickets": True}

    compiled = build_agent_graph(fake_model_node, fake_tool_node)
    assert {"model", "tools"}.issubset(compiled.nodes.keys())

    final_state = asyncio.run(compiled.ainvoke({"rounds": 0, "answering_tickets": False}))
    assert trace == ["model:1", "tools", "model:2"]
    assert final_state["answering_tickets"] is True
    assert final_state["result"].message == "完成"


def test_exceeding_max_agent_turns_stops_with_error_without_extra_tool_run(tmp_path, monkeypatch):
    """验证模型连续 `MAX_AGENT_TURNS` 轮都请求调工具时触发轮数上限熔断，不额外执行末轮工具。

    - **作用是什么**：
      为 `FakeLLM` 预置恰好 `MAX_AGENT_TURNS` 轮工具调用流：当第 `MAX_AGENT_TURNS` 轮模型仍未收敛出答案时，
      条件边应直接路由至 `END`（不再白跑第 `MAX_AGENT_TURNS` 次数据库工具查询，也不发起第 `MAX_AGENT_TURNS + 1` 次模型请求），
      最终推送 502 `error` 事件并将会话标记为 `interrupted` 同时释放会话锁。
    """
    streams = [
        FakeStream(
            chunk(tool_calls=[tool_part('{"order_ref":"NO-001"}', "lookup_orders", f"call_{idx}")])
        )
        for idx in range(MAX_AGENT_TURNS)
    ]
    llm = FakeLLM(*streams)
    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        received = events(request_stream(client))
        assert len(llm.requests) == MAX_AGENT_TURNS
        tool_statuses = [
            data["message"]
            for name, data in received
            if name == "status" and data.get("message") == "正在查询订单"
        ]
        assert len(tool_statuses) == MAX_AGENT_TURNS - 1
        assert received[-1] == ("error", {"code": 502, "message": "未能获得完整有效的回答，请重试"})
        assert not any(name == "done" for name, _ in received)
        cid = next(data["id"] for name, data in received if name == "conversation")
        detail = client.get(
            f"/api/agent/conversations/{cid}",
            headers={"Authorization": "Bearer token"},
        ).json()["data"]
        assert detail["messages"][-1]["status"] == "interrupted"


def test_disconnect_during_tool_stage_stops_before_next_model_turn(tmp_path, monkeypatch):
    """验证首轮模型返回 `tool_calls` 后客户端在工具执行前断线时，立即终止图循环且不发起二轮模型请求。"""
    first_stream = FakeStream(
        chunk(tool_calls=[tool_part('{"order_ref":"NO-001"}', "lookup_orders", "call_1")])
    )
    llm = FakeLLM(first_stream)
    disconnected = False

    async def is_disconnected():
        nonlocal disconnected
        # 首轮模型读取期间保持连接；一旦首轮流关闭进入工具节点，模拟客户端已断开连接
        if first_stream.closed:
            disconnected = True
        return disconnected

    with client_for(tmp_path, monkeypatch, llm) as client:
        seed(client)
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            payload = AgentInput(message="查询订单")
            turn = begin_turn(session, user, payload, STREAM_SYSTEM_PROMPT)
            request = SimpleNamespace(
                app=SimpleNamespace(
                    state=SimpleNamespace(
                        llm_client=llm,
                        settings=client.app.state.settings,
                    )
                ),
                is_disconnected=is_disconnected,
            )

            async def consume_all():
                return [
                    frame
                    async for frame in stream_agent_answer(payload, request, session, user, turn)
                ]

            frames = asyncio.run(consume_all())
            assert len(llm.requests) == 1
            assert all("正在查询订单" not in frame for frame in frames)
            assert all(
                "event: done" not in frame and "event: error" not in frame for frame in frames
            )
            row = session.scalars(
                select(ConversationMessage)
                .where(ConversationMessage.conversation_id == turn.conversation_id)
                .order_by(ConversationMessage.id.desc())
            ).first()
            assert row.status == "interrupted"
            assert session.get(Conversation, turn.conversation_id).active_request_id is None
