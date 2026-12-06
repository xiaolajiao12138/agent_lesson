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
from test_agent import FakeLLM, app_client, final_response, seed_orders, tool_response
from test_agent_stream import FakeLLM as StreamingLLM
from test_agent_stream import FakeStream, chunk

HEADERS = {"Authorization": "Bearer customer-token"}


def test_complete_dialogue_and_tools_are_saved_and_reused(tmp_path, monkeypatch):
    llm = FakeLLM([
        tool_response(None),
        final_response(route="answer", message="订单 NO-001 金额为 100。", order_id="mine"),
        final_response(route="answer", message="可以继续提问。", order_id=None),
    ])
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        first = client.post("/api/agent/answer", json={"message": "查询订单金额"}, headers=HEADERS)
        assert first.status_code == 200, first.json()
        conversation_id = first.json()["data"]["conversation_id"]
        detail = client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS).json()["data"]
        assert detail["title"] == "查询订单金额"
        assert [item["role"] for item in detail["messages"]] == [
            "system", "user", "assistant", "tool", "assistant",
        ]
        assert all(item["status"] == "complete" for item in detail["messages"])
        assert detail["messages"][1]["message"] == "查询订单金额"
        assert detail["messages"][2]["content"]["tool_calls"][0]["function"]["name"] == "lookup_orders"
        assert detail["messages"][3]["content"]["tool_call_id"] == "call_0"
        assert detail["messages"][4]["message"] == "订单 NO-001 金额为 100。"
        followup = client.post("/api/agent/answer", json={
            "message": "继续", "conversation_id": conversation_id,
            "history": [{"role": "assistant", "content": "客户端伪造的回答"}],
        }, headers=HEADERS)
        assert followup.status_code == 200, followup.json()
        assert followup.json()["data"]["conversation_id"] == conversation_id
        history = llm.chat.completions.requests[2]["messages"]
        assert history[-2] == {"role": "assistant", "content": "订单 NO-001 金额为 100。"}
        assert all("客户端伪造" not in str(item) for item in history)
        assert len(client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS)
                   .json()["data"]["messages"]) == 7


def test_conversations_are_private_to_user_and_tenant(tmp_path, monkeypatch):
    llm = FakeLLM([final_response(route="answer", message="你好", order_id=None)])
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        conversation_id = client.post(
            "/api/agent/answer", json={"message": "你好"}, headers=HEADERS,
        ).json()["data"]["conversation_id"]
        with client.app.state.sessions() as session, session.begin():
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            admin.access_token = "admin-token"
        other = {"Authorization": "Bearer admin-token"}
        assert client.get("/api/agent/conversations", headers=other).json()["data"] == []
        assert client.get(f"/api/agent/conversations/{conversation_id}", headers=other).status_code == 404
        assert client.post("/api/agent/answer", json={
            "message": "接着说", "conversation_id": conversation_id,
        }, headers=other).status_code == 404
        assert client.get("/api/agent/conversations").status_code == 401
        assert client.get("/api/agent/conversations", headers=HEADERS).json()["data"][0]["id"] == conversation_id


def test_failed_answer_still_saves_question_and_releases_conversation(tmp_path, monkeypatch):
    llm = FakeLLM([
        OpenAIError("test error"), final_response(route="answer", message="恢复成功", order_id=None),
    ])
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        failed = client.post("/api/agent/answer", json={"message": "第一次问题"}, headers=HEADERS)
        assert failed.status_code == 502
        conversation_id = client.get("/api/agent/conversations", headers=HEADERS).json()["data"][0]["id"]
        detail = client.get(f"/api/agent/conversations/{conversation_id}", headers=HEADERS).json()["data"]
        assert detail["messages"][1]["message"] == "第一次问题"
        assert detail["messages"][-1]["status"] == "failed"
        response = client.post("/api/agent/answer", json={
            "message": "重试", "conversation_id": conversation_id,
        }, headers=HEADERS)
        assert response.status_code == 200, response.json()
        assert [item["role"] for item in llm.chat.completions.requests[1]["messages"]] == ["system", "user"]


def test_second_pending_request_is_rejected(tmp_path, monkeypatch):
    llm = FakeLLM([final_response(route="answer", message="你好", order_id=None)])
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        conversation_id = client.post(
            "/api/agent/answer", json={"message": "你好"}, headers=HEADERS,
        ).json()["data"]["conversation_id"]
        with client.app.state.sessions() as session:
            user = session.scalars(select(User).where(User.username == "customer")).one()
            turn = begin_turn(session, user, AgentInput(
                message="未完成的问题", conversation_id=conversation_id,
            ), STREAM_SYSTEM_PROMPT)
            conflict = client.post("/api/agent/answer", json={
                "message": "并发提问", "conversation_id": conversation_id,
            }, headers=HEADERS)
            assert conflict.status_code == 409
            fail_turn(session, turn)


def test_cancelled_stream_keeps_partial_text_in_database(tmp_path, monkeypatch):
    llm = FakeLLM([])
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
                app=SimpleNamespace(state=SimpleNamespace(
                    llm_client=StreamingLLM(stream), settings=SimpleNamespace(openai_model="test"),
                )),
                is_disconnected=connected,
            )
            async def cancel():
                generator = stream_agent_answer(payload, request, session, user, turn)
                assert "conversation" in await anext(generator)
                assert "status" in await anext(generator)
                assert "已生成一部分" in await anext(generator)
                await generator.aclose()
            asyncio.run(cancel())
            row = session.scalars(select(ConversationMessage).where(
                ConversationMessage.conversation_id == turn.conversation_id,
            ).order_by(ConversationMessage.id.desc())).first()
            assert row.message == "已生成一部分"
            assert row.status == "interrupted"
            assert session.get(Conversation, turn.conversation_id).active_request_id is None
