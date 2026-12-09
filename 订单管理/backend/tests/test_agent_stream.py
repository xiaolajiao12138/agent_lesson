import asyncio
import copy
import json
from types import SimpleNamespace

import pytest
from fastapi.testclient import TestClient
from openai import OpenAIError
from sqlalchemy import select

from app.core.config import Settings
from app.main import create_app
from app.models.order import Order
from app.models.user import User
from app.schemas.agent import AgentInput
from app.services.agent_stream import stream_agent_answer


def chunk(content=None, tool_calls=None, finish_reason=None):
    delta = SimpleNamespace(content=content, tool_calls=tool_calls)
    return SimpleNamespace(choices=[SimpleNamespace(delta=delta, finish_reason=finish_reason)])


def tool_part(arguments, name=None, call_id=None):
    return SimpleNamespace(
        index=0, id=call_id,
        function=SimpleNamespace(name=name, arguments=arguments),
    )


class FakeStream:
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
    import app.main as main_module
    monkeypatch.setattr(main_module, "create_async_openai_client", lambda _settings: llm)
    return TestClient(create_app(Settings(
        database_url=f"sqlite:///{(tmp_path / 'stream.db').as_posix()}",
        openai_api_key="test-key", openai_model="fake-stream",
    )))


def seed(client):
    with client.app.state.sessions() as session, session.begin():
        user = session.scalars(select(User).where(User.username == "customer")).one()
        user.access_token = "token"
        session.add(Order(
            id="mine", order="NO-001", username="customer", role="customer", money="100",
            status="paid", created_at="2026-12-04T00:00:00Z",
        ))


def request_stream(client):
    return client.post(
        "/api/agent/answer/stream", json={"message": "查询订单", "history": []},
        headers={"Authorization": "Bearer token"},
    )


def events(response):
    assert response.status_code == 200, response.text
    assert response.headers["content-type"].startswith("text/event-stream")
    return [
        (frame.splitlines()[0][7:], json.loads(frame.splitlines()[1][6:]))
        for frame in response.text.strip().split("\n\n")
    ]


def test_explicit_handoff_finishes_without_model(tmp_path, monkeypatch):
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


@pytest.mark.parametrize("reply", [
    "您当前已通过的工单有 2 个：\n请查看工单列表。",
    '{"route":"answer","order_id":null,"message":"工单查询完成。"}',
])
def test_ticket_tool_finishes_with_json_or_plain_text(tmp_path, monkeypatch, reply):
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


@pytest.mark.parametrize("content", [
    '{"route":"answer","order_id":"another-users-order"}\n不应显示这段内容。',
    "不是约定的元信息\n不应显示这段内容。",
])
def test_bad_metadata_never_becomes_an_answer_card(tmp_path, monkeypatch, content):
    with client_for(tmp_path, monkeypatch, FakeLLM(FakeStream(chunk(content)))) as client:
        seed(client)
        received = events(request_stream(client))
    assert received[-1][0] == "error"
    assert not any(name in {"delta", "done"} for name, _ in received)


def test_interrupted_stream_has_error_and_no_done(tmp_path, monkeypatch):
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
    stream = FakeStream(
        chunk('{"route":"answer","order_id":null}\n第一段'), chunk("第二段")
    )
    llm = FakeLLM(stream)

    async def is_disconnected():
        return False

    request = SimpleNamespace(
        app=SimpleNamespace(state=SimpleNamespace(llm_client=llm, settings=SimpleNamespace(openai_model="test"))),
        is_disconnected=is_disconnected,
    )

    async def scenario():
        generator = stream_agent_answer(AgentInput(message="你好"), request, None, None)
        assert "event: status" in await anext(generator)
        assert "第一段" in await anext(generator)
        assert stream.consumed == 1
        await generator.aclose()
        assert stream.closed

    asyncio.run(scenario())
