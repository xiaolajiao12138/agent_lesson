"""售后工单人工确认（HITL）、AsyncSqliteSaver 断点恢复、并发互斥与崩溃补偿集成测试。"""

import asyncio
import json
from types import SimpleNamespace

from sqlalchemy import select, text

from app.models.conversation import Conversation, ConversationMessage, ConversationTicketDraft
from app.models.order import Order
from app.models.ticket import Ticket
from app.models.user import User
from app.schemas.agent import AgentInput, AgentResumeInput
from app.services.agent import STREAM_SYSTEM_PROMPT
from test_agent import app_client, final_stream, seed_orders
from test_agent_stream import FakeLLM, FakeStream, chunk, events

HEADERS = {"Authorization": "Bearer customer-token"}


def draft_tool_stream(order_ref: str = "NO-001", question: str = "商品外包装破损，申请售后退换", call_id: str = "call_draft_1"):
    """构造发起 `prepare_after_sales_ticket` 工具调用的模拟模型流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name="prepare_after_sales_ticket",
            arguments=json.dumps(
                {"order_ref": order_ref, "question": question},
                ensure_ascii=False,
            ),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def lookup_tool_stream(order_ref: str | None = None, call_id: str = "call_lookup_1"):
    """构造发起 `lookup_orders` 工具调用的模拟模型流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name="lookup_orders",
            arguments=json.dumps({"order_ref": order_ref}, ensure_ascii=False),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def test_hitl_pause_refresh_edit_confirm_creates_ticket_and_allows_next_turn(tmp_path, monkeypatch):
    """验证生成草稿暂停 -> 刷新恢复详情 -> 拦截待确认期新消息 -> 微调描述确认建单 -> 后续正常续聊。"""
    llm = FakeLLM(
        lookup_tool_stream(None),
        draft_tool_stream("NO-001", "商品包装破损申请退货"),
        final_stream(route="answer", message="后续普通问答正常回复", order_id=None),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        paused = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我为这笔订单申请售后"},
                headers=HEADERS,
            )
        )
        assert paused[-1][0] == "approval_required"
        approval_payload = paused[-1][1]
        cid = approval_payload["conversation_id"]
        draft = approval_payload["draft"]
        assert draft["order_id"] == "mine"
        assert draft["order_no"] == "NO-001"
        assert draft["question"] == "商品包装破损申请退货"
        assert "idempotency_key" not in draft

        # 1. 确认前：工单表必须为 0 条，会话锁已释放，决策表为 PENDING
        with client.app.state.sessions() as session:
            assert session.scalars(select(Ticket)).all() == []
            conv = session.get(Conversation, cid)
            assert conv.active_request_id is None
            assert conv.pending_draft["draft_id"] == draft["draft_id"]
            decision = session.get(ConversationTicketDraft, draft["draft_id"])
            assert decision is not None and decision.status == "PENDING"

        # 2. 模拟刷新页面拉取会话详情：返回待确认草稿及刚发送的 user 消息，不泄露幂等键
        detail_resp = client.get(f"/api/agent/conversations/{cid}", headers=HEADERS)
        assert detail_resp.status_code == 200
        detail = detail_resp.json()["data"]
        assert detail["draft_status"] == "PENDING"
        assert detail["can_cancel"] is False
        assert detail["pending_draft"] == draft
        assert any(m["role"] == "user" and m["message"] == "帮我为这笔订单申请售后" for m in detail["messages"])

        # 3. 待确认期间：拒绝同会话发送新消息（409），拒绝前端篡改传入 order_id（422）
        blocked = client.post(
            "/api/agent/answer/stream",
            json={"message": "我再问个别的问题", "conversation_id": cid},
            headers=HEADERS,
        )
        assert blocked.status_code == 409

        tampered = client.post(
            "/api/agent/answer/resume",
            json={
                "conversation_id": cid,
                "draft_id": draft["draft_id"],
                "action": "confirm",
                "question": "试图篡改订单",
                "order_id": "other",
            },
            headers=HEADERS,
        )
        assert tampered.status_code == 422

        # 4. 用户微调问题描述后确认提交
        resumed = events(
            client.post(
                "/api/agent/answer/resume",
                json={
                    "conversation_id": cid,
                    "draft_id": draft["draft_id"],
                    "action": "confirm",
                    "question": "商品外包装破损，申请仅退运费补偿",
                },
                headers=HEADERS,
            )
        )
        assert resumed[-1][0] == "done"
        done_data = resumed[-1][1]
        assert done_data["ticket"] is not None
        ticket_code = done_data["ticket"]["code"]
        assert ticket_code.startswith("TKT-")
        assert done_data["ticket"]["order_id"] == "mine"
        assert done_data["ticket"]["question"] == "商品外包装破损，申请仅退运费补偿"

        # 5. 确认后：工单仅 1 条，pending_draft 为真 SQL NULL，所有消息转 complete，历史保留 ticket
        with client.app.state.sessions() as session:
            tickets = session.scalars(select(Ticket)).all()
            assert len(tickets) == 1
            assert tickets[0].code == ticket_code
            is_sql_null = session.scalar(
                select(text("pending_draft IS NULL"))
                .select_from(Conversation)
                .where(Conversation.id == cid)
            )
            assert is_sql_null == 1
            decision = session.get(ConversationTicketDraft, draft["draft_id"])
            assert decision.status == "CONFIRMED"
            assert decision.ticket_id == tickets[0].id

        after_detail = client.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert after_detail["pending_draft"] is None
        assert after_detail["draft_status"] is None
        assert all(m["status"] == "complete" for m in after_detail["messages"])
        assert after_detail["messages"][-1]["content"]["ticket"]["code"] == ticket_code

        # 6. 同一会话继续下一轮普通提问：正常通过且无上一轮脏状态残留
        followup = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "谢谢，再问一下发货时效", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert followup[-1][0] == "done"
        assert followup[-1][1]["message"] == "后续普通问答正常回复"
        assert followup[-1][1].get("ticket") is None


def test_hitl_resume_survives_app_restart_with_sqlite_checkpointer(tmp_path, monkeypatch):
    """验证后端应用重启（全新 create_app 实例加载磁盘 SQLite 与 Checkpointer）后仍能从断点恢复建单。"""
    llm_before = FakeLLM(draft_tool_stream("NO-001", "重启前生成的售后草稿"))
    with app_client(tmp_path, monkeypatch, llm_before) as client1:
        seed_orders(client1)
        paused = events(
            client1.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给 NO-001 申请售后"},
                headers=HEADERS,
            )
        )
        assert paused[-1][0] == "approval_required"
        cid = paused[-1][1]["conversation_id"]
        draft_id = paused[-1][1]["draft"]["draft_id"]

    # client1 已退出并关闭连接池与 checkpointer；启动全新 client2（无需再调大模型即可完成确认）
    llm_after = FakeLLM()
    with app_client(tmp_path, monkeypatch, llm_after) as client2:
        resumed = events(
            client2.post(
                "/api/agent/answer/resume",
                json={
                    "conversation_id": cid,
                    "draft_id": draft_id,
                    "action": "confirm",
                    "question": "重启后用户确认提交的描述",
                },
                headers=HEADERS,
            )
        )
        assert resumed[-1][0] == "done"
        assert resumed[-1][1]["ticket"]["question"] == "重启后用户确认提交的描述"
        assert not llm_after.requests


def test_hitl_cancel_and_stale_draft_replay_protection(tmp_path, monkeypatch):
    """验证取消草稿不建单并返回标准文案，且新建草稿 D2 后重放旧草稿 D1 返回 409 不破坏 D2。"""
    llm = FakeLLM(
        draft_tool_stream("NO-001", "草稿一", call_id="call_d1"),
        draft_tool_stream("NO-001", "草稿二", call_id="call_d2"),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        p1 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "订单 NO-001 申请售后"},
                headers=HEADERS,
            )
        )
        cid = p1[-1][1]["conversation_id"]
        d1_id = p1[-1][1]["draft"]["draft_id"]

        cancelled = events(
            client.post(
                "/api/agent/answer/resume",
                json={"conversation_id": cid, "draft_id": d1_id, "action": "cancel"},
                headers=HEADERS,
            )
        )
        assert cancelled[-1][0] == "done"
        assert cancelled[-1][1]["message"] == "已取消，未提交售后申请"
        assert cancelled[-1][1].get("ticket") is None

        with client.app.state.sessions() as session:
            assert session.scalars(select(Ticket)).all() == []
            assert session.get(ConversationTicketDraft, d1_id).status == "CANCELLED"

        # 再次在同一会话生成新草稿 D2
        p2 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "还是帮我给 NO-001 申请售后", "conversation_id": cid},
                headers=HEADERS,
            )
        )
        assert p2[-1][0] == "approval_required"
        d2_id = p2[-1][1]["draft"]["draft_id"]
        assert d2_id != d1_id

        # 尝试重放旧的 D1 确认请求 -> 必须返回 409，且 D2 完好无损
        replay_old = client.post(
            "/api/agent/answer/resume",
            json={
                "conversation_id": cid,
                "draft_id": d1_id,
                "action": "confirm",
                "question": "旧草稿重放",
            },
            headers=HEADERS,
        )
        assert replay_old.status_code == 409
        detail = client.get(f"/api/agent/conversations/{cid}", headers=HEADERS).json()["data"]
        assert detail["pending_draft"]["draft_id"] == d2_id
        assert detail["draft_status"] == "PENDING"


def test_hitl_security_ownership_concurrent_tabs_and_lock_fencing(tmp_path, monkeypatch):
    """验证越权订单拦截、他人访问 404、双标签页并发确认/取消互斥（409）以及旧锁持有者隔离。"""
    from app.services.conversations import begin_resume_turn, fail_turn

    llm = FakeLLM(
        # 场景 1：模型试图为他人订单 NO-002 生成售后草稿 -> 不暂停，返回错误观察给模型继续回答
        draft_tool_stream("NO-002", "试图挂他人订单"),
        final_stream(route="answer", message="未找到属于您的订单 NO-002，请核实单号。", order_id=None),
        # 场景 2：合法订单 NO-001 生成草稿
        draft_tool_stream("NO-001", "合法订单售后草稿"),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)
        # 1. 他人订单不会触发暂停
        unowned = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给 NO-002 申请售后"},
                headers=HEADERS,
            )
        )
        assert unowned[-1][0] == "done"
        assert "NO-002" in unowned[-1][1]["message"]

        # 2. 合法生成草稿
        paused = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给 NO-001 申请售后"},
                headers=HEADERS,
            )
        )
        cid = paused[-1][1]["conversation_id"]
        draft_id = paused[-1][1]["draft"]["draft_id"]

        # 3. 管理员/他人访问该会话详情或恢复接口均返回 404
        with client.app.state.sessions() as session, session.begin():
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            admin.access_token = "admin-token"
        admin_headers = {"Authorization": "Bearer admin-token"}
        assert client.get(f"/api/agent/conversations/{cid}", headers=admin_headers).status_code == 404
        assert (
            client.post(
                "/api/agent/answer/resume",
                json={"conversation_id": cid, "draft_id": draft_id, "action": "cancel"},
                headers=admin_headers,
            ).status_code
            == 404
        )

        # 4. 模拟标签页 A 率先抢占恢复锁（CONFIRMING），此时旧请求 R1 迟到执行 fail_turn 不能释放 R2 的锁，
        #    且标签页 B 同时提交取消必须返回 409！
        with client.app.state.sessions() as session:
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            resume_turn = asyncio.run(
                begin_resume_turn(
                    session,
                    customer,
                    AgentResumeInput(
                        conversation_id=cid,
                        draft_id=draft_id,
                        action="confirm",
                        question="标签页A确认的描述",
                    ),
                    client.app.state.checkpointer,
                )
            )
            assert resume_turn.lock_id != resume_turn.request_id

            # 模拟旧请求持旧 lock_id 迟到调用 fail_turn -> 不得释放 resume_turn.lock_id！
            stale_turn = SimpleNamespace(
                conversation_id=cid,
                title="旧",
                request_id=resume_turn.request_id,
                lock_id="stale-old-lock-id",
                messages=[],
                finished=False,
            )
            fail_turn(session, stale_turn, text="旧半截", reason="迟到清理")
            assert session.get(Conversation, cid).active_request_id == resume_turn.lock_id

            # 标签页 B 并发发来 cancel -> 返回 409
            tab_b = client.post(
                "/api/agent/answer/resume",
                json={"conversation_id": cid, "draft_id": draft_id, "action": "cancel"},
                headers=HEADERS,
            )
            assert tab_b.status_code == 409

        # 5. 若恢复前订单归属已被变更/撤销：释放锁模拟重试确认时应拒绝建单（404）且 0 工单
        with client.app.state.sessions() as session, session.begin():
            conv = session.get(Conversation, cid)
            conv.active_request_id = None
            decision = session.get(ConversationTicketDraft, draft_id)
            decision.status = "PENDING"
            order = session.get(Order, "mine")
            order.username = "admin"

        revoked = client.post(
            "/api/agent/answer/resume",
            json={
                "conversation_id": cid,
                "draft_id": draft_id,
                "action": "confirm",
                "question": "权限变更后尝试确认",
            },
            headers=HEADERS,
        )
        assert revoked.status_code == 404
        with client.app.state.sessions() as session:
            assert session.scalars(select(Ticket)).all() == []


def test_hitl_crash_compensation_and_missing_checkpoint_safe_cancel(tmp_path, monkeypatch):
    """验证两类跨库不一致恢复：1) 建单已提交但会话未收尾自动补齐；2) 断点丢失时禁止确认但允许安全取消。"""
    from app.schemas.agent import agentticketsInput
    from app.services.tickets import create_ticket

    llm = FakeLLM(
        draft_tool_stream("NO-001", "崩溃测试草稿A", call_id="call_crash_a"),
        draft_tool_stream("NO-001", "断点丢失草稿B", call_id="call_crash_b"),
    )
    with app_client(tmp_path, monkeypatch, llm) as client:
        seed_orders(client)

        # --- 故障 A：用户已选 CONFIRMING 且 create_ticket 已落库，但进程在 complete_turn 前崩溃 ---
        pa = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "申请售后A"},
                headers=HEADERS,
            )
        )
        cid_a = pa[-1][1]["conversation_id"]
        draft_a = pa[-1][1]["draft"]["draft_id"]

        with client.app.state.sessions() as session:
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            row_draft = session.get(ConversationTicketDraft, draft_a)
            row_draft.status = "CONFIRMING"
            row_draft.question = "崩溃前已冻结的用户修改描述"
            session.commit()
            created = create_ticket(
                session,
                customer,
                agentticketsInput(order_id="mine", question=row_draft.question),
                row_draft.idempotency_key,
            )

        # 刷新查询会话详情时自动对账补齐，不建重单，直接展示已完成结果且清空挂起态
        repaired = client.get(f"/api/agent/conversations/{cid_a}", headers=HEADERS).json()["data"]
        assert repaired["pending_draft"] is None
        assert repaired["draft_status"] is None
        assert repaired["messages"][-1]["content"]["ticket"]["code"] == created.code
        with client.app.state.sessions() as session:
            assert len(session.scalars(select(Ticket)).all()) == 1
            assert session.get(ConversationTicketDraft, draft_a).status == "CONFIRMED"

        # --- 故障 B：业务库处于 PENDING，但检查点记录意外丢失 ---
        pb = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "申请售后B"},
                headers=HEADERS,
            )
        )
        cid_b = pb[-1][1]["conversation_id"]
        draft_b = pb[-1][1]["draft"]["draft_id"]

        # 模拟检查点线程数据丢失
        asyncio.run(client.app.state.checkpointer.adelete_thread(cid_b))

        lost_detail = client.get(f"/api/agent/conversations/{cid_b}", headers=HEADERS).json()["data"]
        assert lost_detail["draft_status"] == "RECOVERY_REQUIRED"
        assert lost_detail["can_cancel"] is True

        # 断点丢失且尚无决策时禁止直接确认（409），但允许经 CAS 安全取消解锁会话
        confirm_lost = client.post(
            "/api/agent/answer/resume",
            json={
                "conversation_id": cid_b,
                "draft_id": draft_b,
                "action": "confirm",
                "question": "尝试确认丢失断点的草稿",
            },
            headers=HEADERS,
        )
        assert confirm_lost.status_code == 409

        cancel_lost = events(
            client.post(
                "/api/agent/answer/resume",
                json={"conversation_id": cid_b, "draft_id": draft_b, "action": "cancel"},
                headers=HEADERS,
            )
        )
        assert cancel_lost[-1][0] == "done"
        assert cancel_lost[-1][1]["message"] == "已取消，未提交售后申请"
        after_b = client.get(f"/api/agent/conversations/{cid_b}", headers=HEADERS).json()["data"]
        assert after_b["pending_draft"] is None
        assert after_b["draft_status"] is None
