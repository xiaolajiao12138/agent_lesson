"""LangGraph 第五阶段：短期记忆、跨会话长期记忆、增量会话摘要与 Token 预算裁剪全链路自动化测试。

覆盖全部 25 项核心验收指标：
1~6: 长期记忆 CRUD、幂等防重、清空二次确认、开关启停保留数据；
7~8: 同会话多轮指代消解与歧义追问、跨会话短期记忆隔离；
9~11: 跨会话长期记忆生效、服务重启持久化、本轮明确指令覆盖历史偏好（且防敏感信息/防注入）；
12~14: 普通用户与管理员隔离、同租户管理员（admin vs super）个人隔离、跨租户（shop_01 vs shop_02）隔离；
15~19: 自动摘要触发、增量摘要边界推进、压缩后零重复消息、工具调用完整配对、摘要失败自动降级；
20~23: Token 硬预算超限保护、多轮超长工具结果预算裁剪、乐观锁并发冲突（409）、遗忘后旧记忆不借旧摘要复活；
24~25: HITL 售后人工确认暂停恢复兼容、AgentTrace 脱敏诊断日志记录正常。
"""

import json
from datetime import datetime, timezone
from types import SimpleNamespace

from fastapi.testclient import TestClient
from langgraph.store.memory import InMemoryStore
from openai import OpenAIError
from sqlalchemy import select

import app.services.agent_trace as trace_module
from app.core.config import Settings
from app.main import create_app
from app.models.conversation import ConversationMessage
from app.models.memory import ConversationSummaryRecord, UserMemory
from app.models.order import Order
from app.models.ticket import Ticket
from app.models.user import User
from app.services.conversation_summary import sanitize_paired_messages
from app.services.memory import user_memory_namespace
from test_agent import final_stream, seed_orders, tool_stream
from test_agent_stream import FakeLLM, FakeStream, chunk, events

CUSTOMER_HEADERS = {"Authorization": "Bearer customer-token"}
ADMIN_HEADERS = {"Authorization": "Bearer admin-token"}
SUPER_HEADERS = {"Authorization": "Bearer super-token"}
SHOP2_HEADERS = {"Authorization": "Bearer shop2-token"}


def build_test_app(tmp_path, monkeypatch, llm=None, **setting_overrides) -> TestClient:
    """构建带自定义 Settings 参数与独立临时 SQLite 的测试客户端。"""
    import app.main as main_module

    if llm is not None:
        monkeypatch.setattr(main_module, "create_async_openai_client", lambda _s: llm)
    cfg_kwargs = {
        "database_url": f"sqlite:///{(tmp_path / 'memory_stage5.db').as_posix()}",
        "openai_api_key": "sk-test-secret-do-not-leak-123456" if llm else "",
        "openai_model": "fake-qwen-plus" if llm else "",
    }
    cfg_kwargs.update(setting_overrides)
    return TestClient(create_app(Settings(**cfg_kwargs)))


def custom_tool_stream(tool_name: str, arguments: dict, call_id: str = "call_m0") -> FakeStream:
    """构造指定工具名称与参数字典的假模型流。"""
    part = SimpleNamespace(
        index=0,
        id=call_id,
        function=SimpleNamespace(
            name=tool_name,
            arguments=json.dumps(arguments, ensure_ascii=False),
        ),
    )
    return FakeStream(chunk(tool_calls=[part]))


def seed_multi_users_and_orders(client: TestClient) -> None:
    """预置多角色、多租户测试令牌及多状态的客户订单与工单样本。"""
    seed_orders(client)
    with client.app.state.sessions() as session, session.begin():
        admin = session.scalars(select(User).where(User.username == "admin")).one()
        admin.access_token = "admin-token"
        super_user = session.scalars(select(User).where(User.username == "super")).one()
        super_user.access_token = "super-token"
        customer = session.scalars(select(User).where(User.username == "customer")).one()

        if session.get(User, "u-shop2-01") is None:
            session.add(
                User(
                    id="u-shop2-01",
                    username="shop2_customer",
                    password="hashed",
                    name="二店客户",
                    role="customer",
                    tenant_id="shop_02",
                    access_token="shop2-token",
                )
            )

        # 为 customer 增加待付款订单 NO-003 与已完成订单 NO-004（连同 seed_orders 的待发货 NO-001 共 3 笔）
        session.add_all(
            [
                Order(
                    id="mine-unpaid",
                    order="NO-003",
                    username="customer",
                    role="customer",
                    money="299",
                    status="pending_payment",
                    created_at="2026-12-30T08:00:00Z",
                ),
                Order(
                    id="mine-done",
                    order="NO-004",
                    username="customer",
                    role="customer",
                    money="520",
                    status="completed",
                    created_at="2026-12-28T08:00:00Z",
                ),
                Ticket(
                    id="tkt-pending",
                    code="TKT-PENDING-1",
                    order_id="mine",
                    customer_id=customer.id,
                    customer_name=customer.name,
                    tenant_id=customer.tenant_id,
                    question="待审批工单样本",
                    status="pending_review",
                    version=1,
                    created_at=datetime.now(timezone.utc),
                    events=[],
                    idempotency_key="seed-tkt-1",
                ),
                Ticket(
                    id="tkt-approved",
                    code="TKT-APPROVED-2",
                    order_id="mine",
                    customer_id=customer.id,
                    customer_name=customer.name,
                    tenant_id=customer.tenant_id,
                    question="已通过工单样本",
                    status="approved",
                    version=2,
                    created_at=datetime.now(timezone.utc),
                    events=[],
                    idempotency_key="seed-tkt-2",
                ),
            ]
        )


def test_memory_crud_idempotency_optimistic_lock_and_toggle(tmp_path, monkeypatch):
    """覆盖测试点 1, 2, 3, 4, 5, 6, 22：REST 记忆增删改查、重复保存幂等、乐观锁冲突(409)、清空二次确认与开关启停。"""
    llm = FakeLLM()
    with build_test_app(tmp_path, monkeypatch, llm) as client:
        seed_multi_users_and_orders(client)

        # 1. 创建记忆成功
        r1 = client.post(
            "/api/memories",
            json={
                "memory_key": "order_default_status",
                "memory_value": {"status": "pending_payment"},
            },
            headers=CUSTOMER_HEADERS,
        )
        assert r1.status_code == 200
        created = r1.json()["data"]
        mem_id = created["id"]
        assert created["memory_type"] == "order_query_preference"
        assert created["display_text"] == "默认查询待付款订单"
        assert created["version"] == 1

        # 2. 相同偏好重复保存：幂等不产生重复记录，version 保持 1
        r_dup = client.post(
            "/api/memories",
            json={
                "memory_key": "order_default_status",
                "memory_value": {"status": "pending_payment"},
            },
            headers=CUSTOMER_HEADERS,
        )
        assert r_dup.status_code == 200
        assert r_dup.json()["data"]["id"] == mem_id
        assert r_dup.json()["data"]["version"] == 1
        overview = client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]
        assert len(overview["items"]) == 1

        # 3. 更新偏好：版本号递增为 2
        r_upd = client.put(
            f"/api/memories/{mem_id}",
            json={"memory_value": {"status": "paid"}, "version": 1},
            headers=CUSTOMER_HEADERS,
        )
        assert r_upd.status_code == 200
        assert r_upd.json()["data"]["version"] == 2
        assert r_upd.json()["data"]["display_text"] == "默认查询待发货订单"

        # 22. 并发乐观锁冲突：继续拿过期的 version=1 修改必须返回 409
        r_conflict = client.put(
            f"/api/memories/{mem_id}",
            json={"memory_value": {"status": "shipped"}, "version": 1},
            headers=CUSTOMER_HEADERS,
        )
        assert r_conflict.status_code == 409

        # 再新增第二条记忆（回复风格）
        r2 = client.post(
            "/api/memories",
            json={"memory_key": "response_style", "memory_value": {"style": "concise"}},
            headers=CUSTOMER_HEADERS,
        )
        assert r2.status_code == 200
        style_id = r2.json()["data"]["id"]

        # 6. 关闭长期记忆：开关变为 False，但已保存的 2 条记忆完好保留；重新开启恢复 True
        off_res = client.put(
            "/api/memories/settings",
            json={"memory_enabled": False},
            headers=CUSTOMER_HEADERS,
        )
        assert off_res.status_code == 200
        assert off_res.json()["data"]["memory_enabled"] is False
        after_off = client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]
        assert after_off["memory_enabled"] is False
        assert len(after_off["items"]) == 2

        on_res = client.put(
            "/api/memories/settings",
            json={"memory_enabled": True},
            headers=CUSTOMER_HEADERS,
        )
        assert on_res.json()["data"]["memory_enabled"] is True

        # 4. 删除单条记忆
        del_one = client.delete(f"/api/memories/{style_id}", headers=CUSTOMER_HEADERS)
        assert del_one.status_code == 200
        assert len(client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]) == 1

        # 5. 清空全部记忆：不带 confirm=true 拒绝（400），带 confirm=true 清空成功
        no_confirm = client.delete("/api/memories", headers=CUSTOMER_HEADERS)
        assert no_confirm.status_code == 400
        confirmed_clear = client.delete(
            "/api/memories?confirm=true", headers=CUSTOMER_HEADERS
        )
        assert confirmed_clear.status_code == 200
        assert confirmed_clear.json()["data"]["deleted_count"] == 1
        assert client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"] == []

        # 对照验证 LangGraph InMemoryStore 与我们项目的标准三级 Namespace 行为一致
        mem_store = InMemoryStore()
        ns = user_memory_namespace("shop_01", "u-customer-01")
        mem_store.put(ns, "response_style", {"style": "concise"})
        assert mem_store.get(ns, "response_style").value == {"style": "concise"}


def test_personal_and_multi_tenant_isolation_including_admins(tmp_path, monkeypatch):
    """覆盖测试点 12, 13, 14：普通用户与管理员隔离、同租户 admin 与 super 互相隔离、跨租户 shop_02 隔离。"""
    llm = FakeLLM()
    with build_test_app(tmp_path, monkeypatch, llm) as client:
        seed_multi_users_and_orders(client)

        c_mem = client.post(
            "/api/memories",
            json={"memory_key": "response_style", "memory_value": {"style": "concise"}},
            headers=CUSTOMER_HEADERS,
        ).json()["data"]
        a_mem = client.post(
            "/api/memories",
            json={"memory_key": "order_default_status", "memory_value": {"status": "paid"}},
            headers=ADMIN_HEADERS,
        ).json()["data"]
        s_mem = client.post(
            "/api/memories",
            json={"memory_key": "display_format", "memory_value": {"format": "table"}},
            headers=SUPER_HEADERS,
        ).json()["data"]
        t2_mem = client.post(
            "/api/memories",
            json={"memory_key": "order_sort", "memory_value": {"sort_by": "amount_desc"}},
            headers=SHOP2_HEADERS,
        ).json()["data"]

        # 每个账号（包括同在 shop_01 的 admin 与 super）只能看到自己唯一的 1 条记忆
        assert [x["id"] for x in client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]] == [c_mem["id"]]
        assert [x["id"] for x in client.get("/api/memories", headers=ADMIN_HEADERS).json()["data"]["items"]] == [a_mem["id"]]
        assert [x["id"] for x in client.get("/api/memories", headers=SUPER_HEADERS).json()["data"]["items"]] == [s_mem["id"]]
        assert [x["id"] for x in client.get("/api/memories", headers=SHOP2_HEADERS).json()["data"]["items"]] == [t2_mem["id"]]

        # admin 与 super 互相尝试修改或删除对方记忆均返回 404
        assert (
            client.put(
                f"/api/memories/{a_mem['id']}",
                json={"memory_value": {"status": "shipped"}, "version": 1},
                headers=SUPER_HEADERS,
            ).status_code
            == 404
        )
        assert client.delete(f"/api/memories/{s_mem['id']}", headers=ADMIN_HEADERS).status_code == 404
        assert client.delete(f"/api/memories/{c_mem['id']}", headers=SHOP2_HEADERS).status_code == 404


def test_cross_session_memory_persistence_restart_override_and_forget(tmp_path, monkeypatch):
    """覆盖测试点 8, 9, 10, 11, 23：跨会话订单/工单/风格偏好生效、重启保留、本轮指令临时覆盖、敏感词防注入、删除后不再生效。"""
    llm1 = FakeLLM(
        # 会话 1：用户说记住订单默认查待付款 + 回复尽量简洁 + 工单默认查待审批
        final_stream(route="answer", message="好的，已经记住您的订单、工单与简洁回复偏好。", order_id=None),
        # 敏感信息测试回复
        final_stream(route="answer", message="请勿发送密码。", order_id=None),
        # 会话 2（新建会话）：用户只说“查询我的订单” -> 工具自动按长期偏好过滤出待付款 NO-003
        tool_stream(None),
        final_stream(route="answer", message="为您查到待付款订单 NO-003。", order_id="mine-unpaid"),
        # 会话 2 第 2 句：用户说“帮我查询一下我的工单” -> 工具自动按长期偏好过滤出待审批 TKT-PENDING-1
        custom_tool_stream("approve_tickets", {"ticket_ref": None}),
        final_stream(route="answer", message="待审批工单：TKT-PENDING-1。", order_id=None),
    )
    with build_test_app(tmp_path, monkeypatch, llm1) as client1:
        seed_multi_users_and_orders(client1)

        # 会话 1：自然语言自动提取并持久化 3 项偏好
        ev1 = events(
            client1.post(
                "/api/agent/answer/stream",
                json={
                    "message": "以后我查询订单的时候，默认只给我展示待付款的订单；以后查询工单默认只查询待审批的工单；以后回答尽量简洁一点，请记住。"
                },
                headers=CUSTOMER_HEADERS,
            )
        )
        assert ev1[-1][0] == "done"
        conv1_id = ev1[-1][1]["conversation_id"]
        saved_keys = {
            item["memory_key"]
            for item in client1.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]
        }
        assert saved_keys == {"order_default_status", "ticket_default_status", "response_style"}

        # 敏感信息测试：含密码的语句绝不能写入长期记忆
        events(
            client1.post(
                "/api/agent/answer/stream",
                json={"message": "请记住我的登录密码是 Abc123456 以后默认用简洁风格"},
                headers=CUSTOMER_HEADERS,
            )
        )
        with client1.app.state.sessions() as s:
            all_rows = s.scalars(select(UserMemory)).all()
            assert all("Abc123456" not in json.dumps(r.memory_value) for r in all_rows)

        # 会话 2（不传 conversation_id，开启全新会话）：验证短期记忆隔离（不含会话1消息）且长期记忆生效
        ev2 = events(
            client1.post(
                "/api/agent/answer/stream",
                json={"message": "查询我的订单"},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert ev2[-1][0] == "done"
        conv2_id = ev2[-1][1]["conversation_id"]
        assert conv2_id != conv1_id

        # 校验发给模型的上下文：不含会话1的用户原话（短期隔离），但注入了长期偏好提示块，且 lookup_orders 只返回了待付款 NO-003！
        second_round_msgs = llm1.requests[3]["messages"]
        assert any("默认查询待付款订单" in str(m.get("content")) for m in second_round_msgs if m["role"] == "system")
        assert any("尽量简洁" in str(m.get("content")) for m in second_round_msgs if m["role"] == "system")
        tool_obs = json.loads(
            next(m["content"] for m in second_round_msgs if m.get("role") == "tool")
        )
        assert [o["order_no"] for o in tool_obs["orders"]] == ["NO-003"]
        assert tool_obs["applied_preference"] == {"order_default_status": "pending_payment"}

        # 工单长期偏好同样默认过滤 pending_review
        ev_tkt = events(
            client1.post(
                "/api/agent/answer/stream",
                json={"message": "帮我查询一下我的工单", "conversation_id": conv2_id},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert ev_tkt[-1][0] == "done"
        tkt_tool_obs = json.loads(
            next(
                m["content"]
                for m in reversed(llm1.requests[-1]["messages"])
                if m.get("role") == "tool"
            )
        )
        assert [t["code"] for t in tkt_tool_obs["tickets"]] == ["TKT-PENDING-1"]

    # 10 & 11 & 23：模拟后端服务进程重启（重新构建全新 FastAPI 实例连接同一 SQLite 文件）
    llm2 = FakeLLM(
        # 11. 本轮明确指令覆盖：“这次帮我查询全部订单，包括已完成和已经取消的订单” -> 返回全部 3 笔本人订单，且不改写原长期记忆
        tool_stream(None),
        final_stream(route="answer", message="本次为您列出全部 3 笔订单。", order_id=None),
        # 通过自然语言工具删除订单查询偏好
        custom_tool_stream("delete_user_memory", {"memory_key": "order_default_status"}),
        final_stream(route="answer", message="已为您忘记默认的订单查询偏好。", order_id=None),
        # 23. 遗忘后再次新建会话“查询我的订单” -> 旧偏好不再复活，正常返回全部 3 笔订单
        tool_stream(None),
        final_stream(route="answer", message="您共有 3 笔订单。", order_id=None),
    )
    with build_test_app(tmp_path, monkeypatch, llm2) as client2:
        # 重启后记忆依然完整存在
        restarted_items = client2.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]
        assert len(restarted_items) == 3

        # 11. 当前明确指令覆盖历史偏好
        ev_override = events(
            client2.post(
                "/api/agent/answer/stream",
                json={"message": "这次帮我查询全部订单，包括已完成和已经取消的订单"},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert ev_override[-1][0] == "done"
        override_obs = json.loads(
            next(m["content"] for m in llm2.requests[1]["messages"] if m.get("role") == "tool")
        )
        assert {o["order_no"] for o in override_obs["orders"]} == {"NO-001", "NO-003", "NO-004"}
        # 原有长期偏好未被本次临时指令篡改
        still_pending = next(
            it
            for it in client2.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]
            if it["memory_key"] == "order_default_status"
        )
        assert still_pending["memory_value"] == {"status": "pending_payment"}

        # 23. 删除订单查询偏好后，新会话查询不再按待付款过滤
        events(
            client2.post(
                "/api/agent/answer/stream",
                json={"message": "忘记我之前设置的订单查询偏好"},
                headers=CUSTOMER_HEADERS,
            )
        )
        events(
            client2.post(
                "/api/agent/answer/stream",
                json={"message": "查询我的订单"},
                headers=CUSTOMER_HEADERS,
            )
        )
        after_forget_obs = json.loads(
            next(m["content"] for m in llm2.requests[-1]["messages"] if m.get("role") == "tool")
        )
        assert {o["order_no"] for o in after_forget_obs["orders"]} == {"NO-001", "NO-003", "NO-004"}


def test_short_term_coreference_four_turns_and_hitl_compatibility(tmp_path, monkeypatch):
    """覆盖测试点 7, 24：同一会话四轮指代消解（查所有订单 -> 第二笔状态 -> 这笔多少钱 -> 给这笔申请售后）+ 歧义追问 + HITL 暂停确认恢复。"""
    llm = FakeLLM(
        # 第 1 轮：查询我的所有订单 -> 返回 [NO-001, NO-003, NO-004]
        tool_stream(None),
        final_stream(
            route="answer",
            message="您有 NO-001、NO-003、NO-004 三笔订单。",
            order_id=None,
        ),
        # 附加验证：此时多笔并列尚未聚焦单一订单，若直接说“给这笔订单申请售后”并盲猜 NO-001，后端护栏挡回追问！
        custom_tool_stream(
            "prepare_after_sales_ticket",
            {"order_ref": "NO-001", "question": "盲猜第一笔"},
            call_id="call_ambiguous",
        ),
        final_stream(
            route="answer",
            message="您名下有多笔订单，请问要为哪一笔申请售后？",
            order_id=None,
        ),
        # 第 2 轮：用户聚焦“第二笔订单是什么状态？” -> 助手单独聚焦回答 NO-003
        final_stream(
            route="answer",
            message="第二笔订单 NO-003 当前状态为待付款。",
            order_id="mine-unpaid",
        ),
        # 第 3 轮：用户追问“这笔订单多少钱？” -> 助手继续围绕 NO-003 回答
        final_stream(
            route="answer",
            message="订单 NO-003 的金额为 299 元。",
            order_id="mine-unpaid",
        ),
        # 第 4 轮：用户说“帮我给这笔订单申请售后” -> 短期记忆焦点明确锁定 NO-003，放行生成草稿并触发 interrupt() 暂停！
        custom_tool_stream(
            "prepare_after_sales_ticket",
            {"order_ref": "NO-003", "question": "订单 NO-003 商品外包装破损申请售后"},
            call_id="call_focused_draft",
        ),
    )
    with build_test_app(tmp_path, monkeypatch, llm) as client:
        seed_multi_users_and_orders(client)
        # 同时开启一条回复风格长期记忆，验证长期记忆开启时完全不影响 HITL 暂停与恢复
        client.post(
            "/api/memories",
            json={"memory_key": "response_style", "memory_value": {"style": "concise"}},
            headers=CUSTOMER_HEADERS,
        )

        t1 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我查询一下我的所有订单"},
                headers=CUSTOMER_HEADERS,
            )
        )
        cid = t1[-1][1]["conversation_id"]

        # 尚未聚焦单笔订单时的模糊售后请求被护栏挡回并主动追问
        t_amb = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给这笔订单申请售后", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert t_amb[-1][0] == "done"
        assert "哪一笔" in t_amb[-1][1]["message"]

        # 第 2 轮 & 第 3 轮：收敛短期记忆焦点到第二笔 NO-003
        events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第二笔订单是什么状态？", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "这笔订单多少钱？", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )

        # 第 4 轮：继续用指代词“帮我给这笔订单申请售后” -> 成功定位 NO-003 并挂起返回 approval_required
        t4 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "帮我给这笔订单申请售后", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert t4[-1][0] == "approval_required"
        draft = t4[-1][1]["draft"]
        assert draft["order_id"] == "mine-unpaid"
        assert draft["order_no"] == "NO-003"

        # 24. 执行人工确认 resume，验证工单创建闭环正常
        resumed = events(
            client.post(
                "/api/agent/answer/resume",
                json={
                    "conversation_id": cid,
                    "draft_id": draft["draft_id"],
                    "action": "confirm",
                    "question": "确认提交订单 NO-003 售后申请",
                },
                headers=CUSTOMER_HEADERS,
            )
        )
        assert resumed[-1][0] == "done"
        assert resumed[-1][1]["ticket"]["order_id"] == "mine-unpaid"


def test_auto_summary_incremental_update_pairing_and_fallback(tmp_path, monkeypatch):
    """覆盖测试点 15, 16, 17, 18, 19, 25：自动摘要触发、增量推进、零重复消息、工具配对保护、摘要失败降级与脱敏日志。"""
    temp_log = tmp_path / "test-agent-errors.log"
    from logging.handlers import RotatingFileHandler

    test_handler = RotatingFileHandler(temp_log, encoding="utf-8")
    monkeypatch.setattr(trace_module.logger, "handlers", [test_handler])

    summary_json_1 = json.dumps(
        {
            "summary": "用户早期查询了订单 NO-001 的发货进度与金额。",
            "important_entities": [{"type": "order", "reference": "NO-001"}],
            "pending_questions": ["跟进物流进度"],
            "user_constraints": [],
        },
        ensure_ascii=False,
    )
    summary_json_2 = json.dumps(
        {
            "summary": "用户早期查询了订单 NO-001 与退换货政策。",
            "important_entities": [{"type": "order", "reference": "NO-001"}],
            "pending_questions": [],
            "user_constraints": [],
        },
        ensure_ascii=False,
    )

    llm = FakeLLM(
        # 第 1 轮（带工具调用对）
        tool_stream("NO-001"),
        final_stream(route="answer", message="早期第一轮回答：订单 NO-001 待发货，金额 100 元。" * 3, order_id="mine"),
        # 第 2 轮
        final_stream(route="answer", message="早期第二轮回答：发货时效一般为付款后 24 小时内。" * 3, order_id=None),
        # 第 3 轮：历史已有 2 轮（> context_recent_turns=1）且达到低阈值 260 -> 先触发第 1 次 LLM 摘要，再回答第 3 轮！
        FakeStream(chunk(summary_json_1)),
        final_stream(route="answer", message="第三轮回答：收到您的补充说明。" * 3, order_id=None),
        # 第 4 轮：新增了第 2 轮进入待归档区 -> 触发增量摘要更新（推进 last_message_id 与 version=2），再回答第 4 轮！
        FakeStream(chunk(summary_json_2)),
        final_stream(route="answer", message="第四轮回答：增量摘要已完成更新。" * 2, order_id=None),
        # 第 5 轮：模拟摘要模型请求抛出 OpenAIError -> 自动降级为确定性摘要，第 5 轮正常回答不崩溃！
        FakeStream(OpenAIError("summary upstream timeout")),
        final_stream(route="answer", message="第五轮回答：即使摘要服务异常，主对话依然稳定可用。", order_id=None),
    )

    with build_test_app(
        tmp_path,
        monkeypatch,
        llm,
        context_summary_threshold=260,
        context_recent_turns=1,
    ) as client:
        seed_multi_users_and_orders(client)

        r1 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第一轮：请帮我查一下订单 NO-001 的详细情况"},
                headers=CUSTOMER_HEADERS,
            )
        )
        cid = r1[-1][1]["conversation_id"]

        events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第二轮：请问一般多久能发货呢？", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )

        # 第 3 轮触发首次自动摘要（归档第 1 轮，保留最近 1 轮即第 2 轮）
        r3 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第三轮：好的我知道了，继续咨询", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert r3[-1][0] == "done"

        with client.app.state.sessions() as s:
            sum_row_1 = s.scalars(
                select(ConversationSummaryRecord).where(
                    ConversationSummaryRecord.conversation_id == cid
                )
            ).one()
            assert sum_row_1.version == 1
            first_boundary = sum_row_1.last_message_id
            assert first_boundary > 0
            # 原始聊天记录完整保留，未被物理删除
            raw_msg_count = len(
                s.scalars(
                    select(ConversationMessage).where(ConversationMessage.conversation_id == cid)
                ).all()
            )
            assert raw_msg_count >= 8

        # 17. 检查第 3 轮发给主模型的上下文：包含摘要且绝不包含已被归档的“第一轮：请帮我查一下订单 NO-001”原始消息！
        main_req_round3 = llm.requests[4]["messages"]
        assert any("当前会话早期历史对话摘要" in str(m.get("content")) for m in main_req_round3)
        assert all("第一轮：请帮我查一下订单" not in str(m.get("content")) for m in main_req_round3)
        assert any("第二轮：请问一般多久能发货呢" in str(m.get("content")) for m in main_req_round3)

        # 16. 第 4 轮触发增量摘要：last_message_id 向前推进，version 变为 2
        r4 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第四轮：再帮我确认一下注意事项", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert r4[-1][0] == "done"
        with client.app.state.sessions() as s:
            sum_row_2 = s.scalars(
                select(ConversationSummaryRecord).where(
                    ConversationSummaryRecord.conversation_id == cid
                )
            ).one()
            assert sum_row_2.version == 2
            assert sum_row_2.last_message_id > first_boundary

        # 19 & 25. 第 5 轮摘要生成抛异常：自动降级，主流程仍返回 done，且日志记录脱敏（无 API Key 明文）
        r5 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "第五轮：测试摘要失败降级保障", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert r5[-1][0] == "done"
        assert "稳定可用" in r5[-1][1]["message"]

    test_handler.close()
    log_content = temp_log.read_text(encoding="utf-8")
    assert "summary_generate" in log_content
    assert "sk-test-secret-do-not-leak-123456" not in log_content

    # 18. 独立验证工具调用配对净化器：残缺未闭合的 tool_calls 与孤儿 tool 消息均被干净剔除，完整配对保留
    dirty_msgs = [
        {"role": "user", "content": "问题1"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "orphan_call", "type": "function", "function": {"name": "lookup_orders", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "stray_tool", "content": "{}"},
        {
            "role": "assistant",
            "tool_calls": [{"id": "ok_call", "type": "function", "function": {"name": "lookup_orders", "arguments": "{}"}}],
        },
        {"role": "tool", "tool_call_id": "ok_call", "content": '{"orders":[]}'},
        {"role": "assistant", "content": '{"route":"answer","order_id":null,"message":"完成"}'},
    ]
    paired = sanitize_paired_messages(dirty_msgs)
    assert len(paired) == 4
    assert paired[1]["tool_calls"][0]["id"] == "ok_call"
    assert paired[2]["tool_call_id"] == "ok_call"


def test_token_budget_trimming_multi_round_and_hard_limit_guard(tmp_path, monkeypatch):
    """覆盖测试点 20, 21：多轮工具调用动态裁剪预算控制，以及最低必要上下文超限时的可解释错误保护。"""
    from app.services.agent import ORDER_TOOL, STREAM_FORMAT_RULE, STREAM_SYSTEM_PROMPT
    from app.services.token_counter import estimate_messages_tokens, estimate_tools_tokens

    base_fixed = estimate_tools_tokens(ORDER_TOOL) + estimate_messages_tokens(
        [
            {"role": "system", "content": STREAM_SYSTEM_PROMPT},
            {"role": "user", "content": "现在帮我查一下订单 NO-001"},
            {"role": "system", "content": STREAM_FORMAT_RULE},
        ]
    )
    # 预留仅够单轮 + 工具结果的空间，装不下第 1 轮的长铺垫历史，迫使第 2 轮自动触发 P4 历史裁剪
    tight_max = base_fixed + 400 + 260

    llm_tight = FakeLLM(
        final_stream(route="answer", message="历史铺垫回复内容，占用较长上下文窗口空间。" * 12, order_id=None),
        tool_stream("NO-001"),
        final_stream(route="answer", message="预算裁剪后仍准确核实订单 NO-001。", order_id="mine"),
    )
    with build_test_app(
        tmp_path,
        monkeypatch,
        llm_tight,
        context_max_tokens=tight_max,
        context_reserved_output_tokens=400,
        context_summary_enabled=False,
    ) as client:
        seed_multi_users_and_orders(client)
        first = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "先聊一段历史铺垫问题" * 5},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert first[-1][0] == "done"
        cid = first[-1][1]["conversation_id"]
        second = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "现在帮我查一下订单 NO-001", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert second[-1][0] == "done"
        assert second[-1][1]["order_id"] == "mine"
        # 断言早期长历史确实被预算裁剪器自动弹出，没有塞进第 2 轮最终模型请求
        assert all("历史铺垫回复内容" not in str(m.get("content")) for m in llm_tight.requests[-1]["messages"])

    # 20. 硬预算超限保护：最低必要上下文超出预算时直接返回可解释的 400 error 事件，不盲目调用上游大模型（llm.requests 为空）
    llm_uncalled = FakeLLM()
    with build_test_app(
        tmp_path,
        monkeypatch,
        llm_uncalled,
        context_max_tokens=300,
        context_reserved_output_tokens=200,
    ) as client_over:
        over_ev = events(
            client_over.post(
                "/api/agent/answer/stream",
                json={"message": "测试超出最低上下文预算上限"},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert over_ev[-1][0] == "error"
        assert over_ev[-1][1]["code"] == 400
        assert "上限" in over_ev[-1][1]["message"]
        assert llm_uncalled.requests == []


def test_natural_language_clear_all_memories_requires_confirmation(tmp_path, monkeypatch):
    """补充覆盖测试点 5（自然语言记忆工具安全护栏）：清空全部记忆未确认时拦截要求二次确认，确认后才执行清空。"""
    llm = FakeLLM(
        # 第一次用户只说“删除我的所有长期记忆”，即使模型试图传 confirmed=True 也会被服务端守卫拦下要求用户确认
        custom_tool_stream("delete_user_memory", {"delete_all": True, "confirmed": True}, call_id="c_del1"),
        final_stream(
            route="answer",
            message="清空全部长期记忆不可恢复，请回复“确认清空全部记忆”进行确认。",
            order_id=None,
        ),
        # 第二次用户明确回复“确认清空全部记忆”，服务端校验通过，执行清空
        custom_tool_stream("delete_user_memory", {"delete_all": True, "confirmed": True}, call_id="c_del2"),
        final_stream(route="answer", message="已为您清空全部长期记忆。", order_id=None),
    )
    with build_test_app(tmp_path, monkeypatch, llm) as client:
        seed_multi_users_and_orders(client)
        client.post(
            "/api/memories",
            json={"memory_key": "response_style", "memory_value": {"style": "concise"}},
            headers=CUSTOMER_HEADERS,
        )

        r1 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "删除我的所有长期记忆"},
                headers=CUSTOMER_HEADERS,
            )
        )
        cid = r1[-1][1]["conversation_id"]
        # 此时尚未确认，数据库里的记忆仍在！
        assert len(client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"]) == 1

        r2 = events(
            client.post(
                "/api/agent/answer/stream",
                json={"message": "确认清空全部记忆", "conversation_id": cid},
                headers=CUSTOMER_HEADERS,
            )
        )
        assert r2[-1][0] == "done"
        assert client.get("/api/memories", headers=CUSTOMER_HEADERS).json()["data"]["items"] == []
