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
    return {"Authorization": f"Bearer {token}", "Idempotency-Key": key}


def test_create_ticket_without_order_and_read_it(client):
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
    second = client.post(
        "/api/tickets", json={"question": "人工帮助"}, headers=headers("second-token")
    )
    assert second.status_code == 200
    assert second.json()["data"]["id"] != ticket_id


@pytest.mark.parametrize("payload", [
    {"question": "   "}, {"question": "a" * 2001}, {"question": 123},
    {"question": "帮助", "order_id": ""}, {"question": "帮助", "customer_id": "outsider"},
    {"question": "帮助", "money": "100"},
])
def test_invalid_ticket_input_is_rejected(client, payload):
    assert client.post("/api/tickets", json=payload, headers=headers()).status_code == 422


def test_login_and_idempotency_key_are_required(client):
    payload = {"question": "人工帮助"}
    assert client.post("/api/tickets", json=payload).status_code == 401
    assert client.post(
        "/api/tickets", json=payload, headers={"Authorization": "Bearer customer-token"}
    ).status_code == 422
    assert client.post("/api/tickets", json=payload, headers=headers(key="   ")).status_code == 422


def test_concurrent_retries_only_create_one_ticket(client):
    def submit(_):
        return client.post("/api/tickets", json={"question": "重复提交"}, headers=headers())
    with ThreadPoolExecutor(max_workers=2) as executor:
        responses = list(executor.map(submit, range(2)))
    assert all(item.status_code == 200 for item in responses), [r.json() for r in responses]
    assert len({item.json()["data"]["id"] for item in responses}) == 1
    with client.app.state.sessions() as session:
        assert session.scalar(select(func.count()).select_from(Ticket)) == 1


def test_list_tickets_supports_query_filters(client):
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

    all_rows = client.get("/api/tickets?ticket_id=&status=", headers=headers())
    assert all_rows.status_code == 200
    assert {row["id"] for row in all_rows.json()["data"]} == {first["id"], second["id"]}

    by_id = client.get(f"/api/tickets?ticket_id={first['id']}", headers=headers())
    assert by_id.status_code == 200
    assert [row["id"] for row in by_id.json()["data"]] == [first["id"]]

    by_code = client.get(f"/api/tickets?ticket_id={second['code']}", headers=headers())
    assert by_code.status_code == 200
    assert [row["id"] for row in by_code.json()["data"]] == [second["id"]]

    by_status = client.get("/api/tickets?status=approved", headers=headers())
    assert by_status.status_code == 200
    assert [row["id"] for row in by_status.json()["data"]] == [first["id"]]
