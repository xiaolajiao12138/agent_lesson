"""第 6 课知识库异步后台索引状态机（BackgroundTasks）单元测试。

【作用是什么】
端到端验证知识库文档上传解耦后的异步生命周期与边界容错：
1. 快路径响应：`POST /api/knowledge/upload` 先落主表立即返回 `index_status="processing", chunk_count=0`；
2. 后台完成态：`BackgroundTasks` 独立会话跑完切块与向量化后，`GET /api/knowledge/{doc_id}` 状态流转为 `"ready"` 且可被 `/recall` 检索命中；
3. 失败兜底态：后台切块或 Embedding 抛异常时，异常被捕获落库为 `index_status="failed"` 并记录 `error_message`，绝不卡死在 `processing`；
4. 竞态删除与多租户隔离：后台运行期间文档被用户删除不会崩溃或产生孤儿切片，且 `GET /api/knowledge/{doc_id}` 严格隔离跨租户访问。

【为什么用 TestClient + monkeypatch 验证 BackgroundTasks】
Starlette 的 `TestClient` 会在路由函数构建完 HTTP 响应报文（此时序列化的是 `processing` 状态）之后、
返回给测试代码之前自动在同一线程内执行完 `BackgroundTasks`：
- 因此 `upload_resp.json()` 刚好能断言前端第一时间收到的 `"processing"` 快照；
- 紧接着调用 `GET /api/knowledge/{doc_id}` 又能立即断言后台任务跑完后的 `"ready"` 或 `"failed"` 终态，无需 `sleep` 等待！
"""

from fastapi.testclient import TestClient
from sqlalchemy import select

import app.services.knowledge as knowledge_service
from app.core.config import Settings
from app.core.security import hash_password
from app.main import create_app
from app.models.knowledge import KnowledgeChunk
from app.models.user import User


def _client_for(tmp_path) -> TestClient:
    """创建绑定独立临时 SQLite 文件的 TestClient。"""
    settings = Settings(database_url=f"sqlite:///{tmp_path / 'knowledge-async.db'}")
    return TestClient(create_app(settings))


def _auth_headers(client: TestClient, username: str = "admin", password: str = "123456") -> dict[str, str]:
    """辅助登录并返回 Bearer 鉴权请求头。"""
    resp = client.post("/api/auth/login", json={"username": username, "password": password})
    assert resp.status_code == 200
    token = resp.json()["data"]["access_token"]
    return {"Authorization": f"Bearer {token}"}


def test_upload_returns_processing_then_finishes_ready_and_recallable(tmp_path):
    """验证上传响应立即返回 processing，后台任务完成后转为 ready 并可被 RAG 召回。"""
    with _client_for(tmp_path) as client:
        headers = _auth_headers(client)
        md_bytes = "# 七天无理由退货规则\n\n商品签收次日起七天内保持完好可申请无理由退货，运费由买家承担。".encode("utf-8")

        upload_resp = client.post(
            "/api/knowledge/upload",
            headers=headers,
            files={"file": ("return_policy.md", md_bytes, "text/markdown")},
            data={
                "title": "退货规则说明",
                "category": "after_sales",
                "status": "enabled",
                "tags": '["退货", "运费"]',
            },
        )
        assert upload_resp.status_code == 200
        initial_doc = upload_resp.json()["data"]
        # 路由返回瞬间序列化的是尚未切块的快路径快照
        assert initial_doc["index_status"] == "processing"
        assert initial_doc["chunk_count"] == 0
        assert initial_doc["error_message"] is None

        doc_id = initial_doc["id"]

        # TestClient 返回后 BackgroundTasks 已执行完毕，轮询详情接口应看到 ready 与真实切片数
        detail_resp = client.get(f"/api/knowledge/{doc_id}", headers=headers)
        assert detail_resp.status_code == 200
        ready_doc = detail_resp.json()["data"]
        assert ready_doc["index_status"] == "ready"
        assert ready_doc["chunk_count"] >= 1
        assert ready_doc["error_message"] is None

        # 验证后台入库的切片能被 /api/knowledge/recall 正常检索命中（无 API Key 时自动走关键词混合降级召回）
        recall_resp = client.post(
            "/api/knowledge/recall",
            headers=headers,
            json={"query": "七天无理由退货运费谁承担", "top_k": 3},
        )
        assert recall_resp.status_code == 200
        matches = recall_resp.json()["data"]
        assert len(matches) >= 1
        assert matches[0]["doc_id"] == doc_id


def test_background_indexing_failure_marks_failed_and_records_error(tmp_path, monkeypatch):
    """验证后台向量化发生异常时，文档状态流转为 failed 并持久化错误信息，不会卡在 processing。"""
    def _broken_embed(_texts, _settings=None):
        raise RuntimeError("向量服务连接超时")

    monkeypatch.setattr(knowledge_service, "embed_texts", _broken_embed)

    with _client_for(tmp_path) as client:
        headers = _auth_headers(client)
        upload_resp = client.post(
            "/api/knowledge/upload",
            headers=headers,
            files={"file": (" broken.txt", "测试后台失败兜底内容".encode("utf-8"), "text/plain")},
            data={"title": "异常测试文档", "category": "order", "status": "enabled", "tags": "[]"},
        )
        assert upload_resp.status_code == 200
        doc_id = upload_resp.json()["data"]["id"]

        detail_resp = client.get(f"/api/knowledge/{doc_id}", headers=headers)
        assert detail_resp.status_code == 200
        failed_doc = detail_resp.json()["data"]
        assert failed_doc["index_status"] == "failed"
        assert failed_doc["chunk_count"] == 0
        assert "向量服务连接超时" in (failed_doc["error_message"] or "")


def test_background_task_handles_concurrent_deletion_without_orphan_chunks(tmp_path, monkeypatch):
    """验证后台任务执行外部 Embedding 期间文档被用户删除时，安全退出且不写入孤儿切片。"""
    with _client_for(tmp_path) as client:
        headers = _auth_headers(client)
        # 1. 文档一开始就不存在：静默返回不报错
        knowledge_service.process_knowledge_document_index(
            client.app.state.sessions, "kb-not-exists", client.app.state.settings
        )

        # 2. 模拟耗时的 embed_texts 执行期间，用户刚好把这篇文档删掉了
        target_id: list[str] = []

        def _delete_during_embed(texts, _settings=None):
            if target_id:
                del_resp = client.delete(f"/api/knowledge/{target_id[0]}", headers=headers)
                assert del_resp.status_code == 200
            return [None for _ in texts]

        # 先正常上传，但拦截后台自动执行，改为手动控制时机模拟并发删除
        orig_process = knowledge_service.process_knowledge_document_index
        monkeypatch.setattr("app.api.routes.uploadfile.process_knowledge_document_index", lambda *a, **kw: None)

        upload_resp = client.post(
            "/api/knowledge/upload",
            headers=headers,
            files={"file": ("temp.md", "即将被并发删除的文档正文".encode("utf-8"), "text/markdown")},
            data={"title": "并发删除测试", "category": "order", "status": "enabled", "tags": "[]"},
        )
        doc_id = upload_resp.json()["data"]["id"]
        target_id.append(doc_id)

        monkeypatch.setattr(knowledge_service, "embed_texts", _delete_during_embed)
        orig_process(client.app.state.sessions, doc_id, client.app.state.settings)

        # 文档已被删除，且切片表中绝不残留任何孤儿切片
        assert client.get(f"/api/knowledge/{doc_id}", headers=headers).status_code == 404
        with client.app.state.sessions() as session:
            chunks = session.scalars(
                select(KnowledgeChunk).where(KnowledgeChunk.document_id == doc_id)
            ).all()
            assert chunks == []


def test_get_knowledge_detail_enforces_tenant_isolation(tmp_path):
    """验证新增的 GET /api/knowledge/{doc_id} 严格执行多租户隔离，跨店铺访问返回 404。"""
    with _client_for(tmp_path) as client:
        # 预置一个属于 shop_02 的异店账号
        with client.app.state.sessions() as session:
            with session.begin():
                session.add(
                    User(
                        id="u-shop2-01",
                        username="shop2_admin",
                        password=hash_password("123456"),
                        name="二店店长",
                        role="admin",
                        tenant_id="shop_02",
                    )
                )

        shop1_headers = _auth_headers(client, "admin", "123456")
        shop2_headers = _auth_headers(client, "shop2_admin", "123456")

        upload_resp = client.post(
            "/api/knowledge/upload",
            headers=shop1_headers,
            files={"file": ("shop1.txt", "一号店铺内部机密规范".encode("utf-8"), "text/plain")},
            data={"title": "一店规范", "category": "order", "status": "enabled", "tags": "[]"},
        )
        doc_id = upload_resp.json()["data"]["id"]

        # 一店自己查 -> 200；二店跨租户查 -> 404
        assert client.get(f"/api/knowledge/{doc_id}", headers=shop1_headers).status_code == 200
        assert client.get(f"/api/knowledge/{doc_id}", headers=shop2_headers).status_code == 404
