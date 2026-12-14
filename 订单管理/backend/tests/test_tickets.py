"""人工客服工单（`/api/tickets`）的端到端集成测试：覆盖幂等性、多租户隔离、参数校验、并发安全与筛选查询。

- **作用是什么**：
  验证工单模块在真实 FastAPI 路由、SQLAlchemy ORM 与 SQLite 唯一约束下的完整业务规则，包括：
  1. 创建无订单关联工单及详情读取（去除首尾空白、初始版本与事件流水、不泄露内部敏感字段）；
  2. 绑定订单时的归属权与多租户边界校验（客户仅限本人订单，管理员限本店铺订单，跨店均 404）；
  3. `Idempotency-Key` 幂等重放（同 Key 同请求体返回同一工单，同 Key 篡改请求体返回 409）；
  4. 多角色/多租户读写隔离（同店其他客户、跨店管理员均无法看到或读取他人创建的工单）；
  5. 非法输入参数拦截（422）与登录/幂等键必填校验（401 / 422）；
  6. 多线程并发重复提交相同 `Idempotency-Key` 时只落库一条工单；
  7. 列表查询支持空筛选参数、按工单 ID、按工单编号 `code` 以及按审核后状态 `approved` 过滤。
- **类似的方法 / 替代方案**：
  1. Mock 掉数据库 Session 单独测试路由函数（无法验证 SQLite 唯一索引与并发事务冲突处理）。
  2. 使用 `sqlite:///:memory:` 内存数据库（多线程并发测试时跨线程共享内存库需要特殊配置 `StaticPool`
     且更容易与真实文件库锁行为产生差异）。
  3. 使用 Docker 测试容器（如 `testcontainers` 起 MySQL/PostgreSQL）做重量级集成测试。
- **为什么要用这个方法**：
  使用 `pytest.fixture` + `tmp_path` 为每个测试用例创建独立的临时 SQLite 文件库并预置多租户、
  多角色用户和订单：
  - 每个用例彻底隔离，零脏数据污染；
  - 真实触发数据库约束与事务（对幂等键并发冲突测试尤为关键）；
  - 无需启动外部数据库服务，在本地开发机和 CI 中都能秒级完成全套验证。
"""

from concurrent.futures import ThreadPoolExecutor

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import func, select

from app.core.config import Settings
from app.main import create_app
from app.models.order import Order
from app.models.ticket import Ticket
from app.models.user import User


@pytest.fixture
def client(tmp_path):
    """为每个工单测试用例提供独立临时 SQLite 库与完整多角色/多租户夹具数据的 `TestClient`。

    - **作用是什么**：
      启动指向 `tmp_path / 'tickets.db'` 的 FastAPI 应用，并在数据库内预置 4 个典型测试身份：
      - `customer`（`shop_01` 普通客户，令牌 `customer-token`，订单 `mine`）；
      - `admin`（`shop_01` 店铺管理员，令牌 `admin-token`）；
      - `second`（`shop_01` 同店铺另一客户，令牌 `second-token`，订单 `others`）；
      - `outsider`（`shop_02` 外部店铺管理员，令牌 `outsider-token`，订单 `foreign`）。
      通过 `yield client` 在测试函数退出时自动触发 `TestClient` 的 lifespan 清理。
    - **类似的方法 / 替代方案**：
      1. 使用 `scope="module"` 共享同一个数据库并在每个用例后 `rollback()`（但在涉及多线程并发提交或
         多连接 HTTP 请求时，嵌套事务回滚方案往往会失效）。
      2. 在每个测试函数开头手动调用初始化辅助函数（重复度高）。
    - **为什么要用这个方法**：
      默认函数级作用域（`scope="function"`）的 `yield` fixture 兼顾了简洁性与彻底隔离，
      四个极具代表性的用户+租户矩阵可以覆盖同用户、同店异人、同店管理员、跨店管理员的全部权限组合。
    """
    app = create_app(Settings(database_url=f"sqlite:///{(tmp_path / 'tickets.db').as_posix()}"))
    with TestClient(app) as client:
        with app.state.sessions() as session, session.begin():
            customer = session.scalars(select(User).where(User.username == "customer")).one()
            admin = session.scalars(select(User).where(User.username == "admin")).one()
            customer.access_token = "customer-token"
            admin.access_token = "admin-token"
            session.add_all([
                User(id="second", username="second", password="unused", name="另一客户",
                     role="customer", tenant_id="shop_01", access_token="second-token"),
                User(id="outsider", username="outsider", password="unused", name="另一店铺",
                     role="admin", tenant_id="shop_02", access_token="outsider-token"),
            ])
            session.flush()
            session.add_all([
                Order(id="mine", order="NO-001", username="customer", role="customer", money="100", status="paid", created_at="2026-12-04T00:00:00Z"),
                Order(id="others", order="NO-002", username="second", role="customer", money="200", status="paid", created_at="2026-12-04T00:00:00Z"),
                Order(id="foreign", order="NO-003", username="outsider", role="admin", money="300", status="paid", created_at="2026-12-04T00:00:00Z"),
            ])
        yield client


def headers(token="customer-token", key="submission-1"):
    """构造同时包含 Bearer 鉴权头与 `Idempotency-Key` 幂等键的标准请求头字典。

    - **作用是什么**：
      为工单创建/查询请求提供默认客户身份与默认幂等键，并允许按需只覆写 `token` 或 `key`。
    - **类似的方法 / 替代方案**：
      在每个 `client.post(...)` 中手写 `{"Authorization": ..., "Idempotency-Key": ...}`。
    - **为什么要用这个方法**：
      显著降低测试代码噪音，同时避免因拼错请求头名称导致的假失败。
    """
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key}


def test_create_ticket_without_order_and_read_it(client):
    """验证创建不关联订单的工单时字段清洗、初始状态、审计事件与脱敏响应，以及详情查询一致性。

    - **作用是什么**：
      提交带前后空格的问题 `"  需要人工帮助  "`，断言：
      1. `question` 已去除首尾空格、`order_id` 为 `None`、`customer_id` 自动绑定当前登录客户；
      2. 初始状态为 `pending_review`、乐观锁版本号 `version == 1`、`created_at` 为带 UTC 时区的 ISO 时间；
      3. 首条事件流水为 `created`，且响应体中未泄露 `money`、`idempotency_key` 等内部或非预期字段；
      4. 随后调用 `GET /api/tickets/{id}` 返回的对象与创建返回值完全一致。
    - **类似的方法 / 替代方案**：
      使用快照测试（Snapshot Testing，如 `syrupy`）整体比对响应 JSON（动态 `id` 与 `created_at`
      需要额外脱敏配置，不如显式字段断言清晰）。
    - **为什么要用这个方法**：
      逐项显式断言既能精准检验业务契约，本身也是一份清晰的接口文档。
    """
    response = client.post("/api/tickets", json={"question": "  需要人工帮助  "}, headers=headers())
    assert response.status_code == 200, response.json()
    ticket = response.json()["data"]
    assert ticket["question"] == "需要人工帮助"
    assert ticket["order_id"] is None
    assert ticket["customer_id"] == "u-customer-01"
    assert ticket["status"] == "pending_review"
    assert ticket["version"] == 1
    assert ticket["created_at"].endswith(("Z", "+00:00"))
    assert ticket["events"][0]["action"] == "created"
    assert "money" not in ticket
    assert "idempotency_key" not in ticket
    detail = client.get(f"/api/tickets/{ticket['id']}", headers=headers())
    assert detail.status_code == 200
    assert detail.json()["data"] == ticket


def test_order_ownership_is_checked(client):
    """验证创建工单绑定 `order_id` 时的多角色、多租户归属权校验矩阵。

    - **作用是什么**：
      1. 普通客户绑定本人订单 `"mine"` -> 200 成功；
      2. 普通客户尝试绑定同店他人订单 `"others"`、跨店订单 `"foreign"` 或不存在订单 `"missing"` -> 统一 404；
      3. 同店铺管理员 `admin` 绑定本店客户订单 `"others"` -> 200 成功；
      4. 同店铺管理员 `admin` 尝试绑定外店铺订单 `"foreign"` -> 404 拦截。
    - **类似的方法 / 替代方案**：
      使用 `@pytest.mark.parametrize` 写成权限矩阵表格。
    - **为什么要用这个方法**：
      在同一个用例内按“客户合法 -> 客户越权 -> 管理员合法 -> 管理员跨租户越权”顺序验证，
      一次数据库初始化即可走完完整权限矩阵，且故意对越权和不存在都返回 404，防止探测他人订单号是否存在。
    """
    assert client.post(
        "/api/tickets", json={"question": "需要退货", "order_id": "mine"}, headers=headers()
    ).status_code == 200
    for order_id in ("others", "foreign", "missing"):
        response = client.post(
            "/api/tickets", json={"question": "需要退货", "order_id": order_id},
            headers=headers(key=order_id),
        )
        assert response.status_code == 404
    assert client.post(
        "/api/tickets", json={"question": "核实订单", "order_id": "others"},
        headers=headers(token="admin-token"),
    ).status_code == 200
    assert client.post(
        "/api/tickets", json={"question": "核实订单", "order_id": "foreign"},
        headers=headers(token="admin-token", key="other-tenant"),
    ).status_code == 404


def test_same_key_replays_same_ticket_and_rejects_changed_body(client):
    """验证 `Idempotency-Key` 幂等协议：相同请求重放原结果，同 Key 篡改载荷返回 409 且不重复建单。

    - **作用是什么**：
      1. 使用相同 `Idempotency-Key` 与相同请求体连续提交两次，断言两次返回的工单对象完全一致；
      2. 复用同一个 `Idempotency-Key` 但修改 `question` 或 `order_id`，断言均返回 HTTP 409 冲突；
      3. 直接查数据库 `Ticket` 表总数，确认自始至终只落库了 1 条记录。
    - **类似的方法 / 替代方案**：
      只比较 HTTP 响应而不查数据库行数（若服务端未真正去重但恰好返回旧缓存，可能漏掉脏数据）。
    - **为什么要用这个方法**：
      同时校验 API 响应语义与数据库实际行数（`COUNT(*) == 1`），确保网络重试既不会重复建单，
      也不会被同 Key 不同参数的误用静默覆盖。
    """
    payload = {"question": "售后咨询", "order_id": "mine"}
    first = client.post("/api/tickets", json=payload, headers=headers())
    repeated = client.post("/api/tickets", json=payload, headers=headers())
    assert first.json()["data"] == repeated.json()["data"]
    for changed in ({"question": "修改问题", "order_id": "mine"},
                    {"question": "售后咨询", "order_id": None}):
        assert client.post("/api/tickets", json=changed, headers=headers()).status_code == 409
    with client.app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1


def test_other_customer_and_other_tenant_cannot_read_ticket(client):
    """验证工单读写权限隔离，以及不同用户使用相同 `Idempotency-Key` 互相独立不串单。

    - **作用是什么**：
      1. `customer` 建单后，同店另一客户 `second` 和外店管理员 `outsider` 查列表均为空 `[]`，
         按 ID 查详情均返回 `data=None`（与查询不存在的 `"missing"` 响应一致，防止信息泄漏）；
      2. 本人 `customer` 与本店管理员 `admin` 都能在列表和详情中看到该工单；
      3. `second` 使用与 `customer` 相同的默认 `Idempotency-Key`（`"submission-1"`）提交工单时，
         能够独立创建一张新工单且 ID 不同（验证幂等键作用域是按用户/租户隔离的，不会跨用户碰撞）。
    - **类似的方法 / 替代方案**：
      拆分为“读写隔离测试”和“幂等键跨用户隔离测试”两个独立用例。
    - **为什么要用这个方法**：
      在同一份已建工单的上下文中连续验证列表、详情、管理员可见性以及跨用户同名幂等键隔离，
      把工单模块所有租户/用户边界一次测透。
    """
    assert client.get("/api/tickets", headers=headers()).json()["data"] == []
    ticket_id = client.post(
        "/api/tickets", json={"question": "人工帮助"}, headers=headers()
    ).json()["data"]["id"]
    for token in ("second-token", "outsider-token"):
        assert client.get("/api/tickets", headers=headers(token)).json()["data"] == []
        response = client.get(f"/api/tickets/{ticket_id}", headers=headers(token))
        assert response.status_code == 200
        assert response.json()["data"] is None
    missing = client.get("/api/tickets/missing", headers=headers())
    for auth_headers in (headers(), headers("admin-token")):
        result = client.get("/api/tickets", headers=auth_headers)
        assert result.status_code == 200
        assert [row["id"] for row in result.json()["data"]] == [ticket_id]
    assert missing.status_code == 200
    assert missing.json()["data"] is None
    assert client.get(
        f"/api/tickets/{ticket_id}", headers=headers("admin-token")
    ).status_code == 200
    # 另一客户复用相同的 Idempotency-Key("submission-1") 必须能新建属于自己的工单，绝不返回 customer 的工单
    second = client.post(
        "/api/tickets", json={"question": "人工帮助"}, headers=headers("second-token")
    )
    assert second.status_code == 200
    assert second.json()["data"]["id"] != ticket_id


# 参数化枚举 6 类非法工单输入：纯空格、超长（2001 字符）、错误类型、空 order_id，
# 以及客户端试图篡改敏感/未声明字段（customer_id、money）的越权注入载荷。
@pytest.mark.parametrize("payload", [
    {"question": "   "}, {"question": "a" * 2001}, {"question": 123},
    {"question": "帮助", "order_id": ""}, {"question": "帮助", "customer_id": "outsider"},
    {"question": "帮助", "money": "100"},
])
def test_invalid_ticket_input_is_rejected(client, payload):
    """验证各类非法字段或试图越权篡改 `customer_id`/`money` 的工单请求一律被拒绝（422）。

    - **作用是什么**：
      确认 FastAPI + Pydantic 入参 Schema 严格拦截空白问题、超长文本、错误类型及多余字段。
    - **类似的方法 / 替代方案**：
      直接对 Pydantic 模型调用 `model_validate` 做纯单元测试（不经过 HTTP 路由层）。
    - **为什么要用这个方法**：
      通过真实 `POST /api/tickets` 配合 `@pytest.mark.parametrize`，既把 6 组反例展开为独立用例，
      又验证了 FastAPI 校验失败后确实返回 422 状态码。
    """
    assert client.post("/api/tickets", json=payload, headers=headers()).status_code == 422


def test_login_and_idempotency_key_are_required(client):
    """验证创建工单强制要求登录认证（401）以及非空 `Idempotency-Key` 请求头（422）。

    - **作用是什么**：
      依次测试：不带登录头返回 401；已登录但缺失 `Idempotency-Key` 返回 422；
      `Idempotency-Key` 为纯空格 `"   "` 返回 422。
    - **类似的方法 / 替代方案**：
      用 `@pytest.mark.parametrize` 把 `(headers, expected_status)` 表格化。
    - **为什么要用这个方法**：
      仅 3 条前置门禁断言，顺序书写最直观地呈现“先鉴权 401、再校验幂等头 422”的接口契约。
    """
    payload = {"question": "人工帮助"}
    assert client.post("/api/tickets", json=payload).status_code == 401
    assert client.post(
        "/api/tickets", json=payload, headers={"Authorization": "Bearer customer-token"}
    ).status_code == 422
    assert client.post("/api/tickets", json=payload, headers=headers(key="   ")).status_code == 422


def test_concurrent_retries_only_create_one_ticket(client):
    """验证两个线程并发提交相同 `Idempotency-Key` 时，系统能妥善处理数据库唯一键竞争且只建一张工单。

    - **作用是什么**：
      使用 `ThreadPoolExecutor(max_workers=2)` 同时向 `/api/tickets` 发出两条一模一样的创建请求，
      断言：
      1. 两个请求都返回 200（后到达者在捕获唯一约束冲突后能平滑回查并返回已创建的同一工单，而不是 500 崩溃）；
      2. 两者拿到的工单 ID 集合大小为 1（同一张工单）；
      3. 数据库 `Ticket` 表实际只有 1 条记录。
    - **类似的方法 / 替代方案**：
      1. 使用 `asyncio.gather` + `httpx.AsyncClient` 发起异步并发请求。
      2. Mock `session.commit` 抛出 `IntegrityError` 模拟并发冲突（虽确定但无法验证真实 SQLite 锁与事务行为）。
    - **为什么要用这个方法**：
      `TestClient` 是同步客户端，搭配标准库 `ThreadPoolExecutor` 即可零依赖地在真实临时 SQLite 文件上
      制造并发重复提交场景（如前端用户双击提交或弱网重试），直接验证幂等逻辑的并发安全性。
    """
    def submit(_):
        return client.post("/api/tickets", json={"question": "重复提交"}, headers=headers())
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(submit, range(2)))
    assert all(item.status_code == 200 for item in responses), [r.json() for r in responses]
    assert len({item.json()["data"]["id"] for item in responses}) == 1
    with client.app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1


def test_list_tickets_supports_query_filters(client):
    """验证工单列表接口支持空查询参数、按工单主键 ID、按工单业务编号 `code` 及按状态筛选。

    - **作用是什么**：
      先创建两张工单（`first`、`second`），再由 `admin` 通过 `/api/tickets/review` 审核通过 `first`
      （使其状态变为 `approved`，而 `second` 仍为 `pending_review`），随后分别测试 4 种查询组合：
      1. `?ticket_id=&status=`（前端清空筛选框传空字符串时，应等价于不筛选并返回全部 2 条）；
      2. `?ticket_id=<uuid>` 精确按主键匹配 `first`；
      3. `?ticket_id=<code>` 按可读工单编号匹配 `second`；
      4. `?status=approved` 按审核状态筛选出已通过的 `first`。
    - **类似的方法 / 替代方案**：
      直接往数据库表 `INSERT` 预设不同状态的 `Ticket` 记录再测 GET 筛选。
    - **为什么要用这个方法**：
      通过真实的创建与审核接口（`POST /api/tickets` -> `POST /api/tickets/review`）推动状态流转，
      顺带验证了审核流转接口与列表筛选接口之间的端到端联动一致性。
    """
    first = client.post(
        "/api/tickets", json={"question": "工单A"}, headers=headers(key="q-1")
    ).json()["data"]
    second = client.post(
        "/api/tickets", json={"question": "工单B"}, headers=headers(key="q-2")
    ).json()["data"]
    review = client.post(
        "/api/tickets/review",
        json={
            "ticket_id": first["id"],
            "tenant_id": "shop_01",
            "reject_reason": "",
            "version": first["version"],
        },
        headers=headers(token="admin-token"),
    )
    assert review.status_code == 200

    # 空查询参数等价于不设过滤条件，返回当前用户的全部工单
    all_rows = client.get("/api/tickets?ticket_id=&status=", headers=headers())
    assert all_rows.status_code == 200
    assert {row["id"] for row in all_rows.json()["data"]} == {first["id"], second["id"]}

    # 支持按数据库主键 id 精确查询
    by_id = client.get(f"/api/tickets?ticket_id={first['id']}", headers=headers())
    assert by_id.status_code == 200
    assert [row["id"] for row in by_id.json()["data"]] == [first["id"]]

    # 同一个 ticket_id 查询参数也兼容按可读工单编号 code 精确查询
    by_code = client.get(f"/api/tickets?ticket_id={second['code']}", headers=headers())
    assert by_code.status_code == 200
    assert [row["id"] for row in by_code.json()["data"]] == [second["id"]]

    # 支持按审核状态 status 过滤
    by_status = client.get("/api/tickets?status=approved", headers=headers())
    assert by_status.status_code == 200
    assert [row["id"] for row in by_status.json()["data"]] == [first["id"]]
