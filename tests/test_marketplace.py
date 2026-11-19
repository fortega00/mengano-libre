import pytest
from fastapi.testclient import TestClient

from agent.api import create_app
from agent.config import Settings
from agent.db import Store
from marketplace.app import INTERNAL_TOKEN, Notifications, WebhookMessage, app


WEBHOOK = {
    "delivery_id": "delivery-1",
    "chat_id": "chat-1",
    "sale_id": "ML-1001",
    "message": "Tu paquete está en camino.",
    "sale_status": "ACTIVA",
}


def test_marketplace_purchase_api_exposes_only_commercial_state(tmp_path):
    settings = Settings(db_path=tmp_path / "app.db")
    agent = create_app(settings)
    headers = {"X-Internal-Token": settings.internal_token}
    with TestClient(agent, headers=headers) as client:
        purchases = client.get("/api/v1/sales").raise_for_status().json()["sales"]
        for purchase in purchases:
            assert purchase.keys() == {"sale_id", "product", "status"}
            assert purchase["status"] == "ACTIVA"
        assert "Rosario" in agent.state.store.snapshot("chat-1", "ML-1001")["sale"]["location"]
        with agent.state.store.transaction() as conn:
            conn.execute("UPDATE trackings SET status = 'CANCELADA' WHERE sale_id = 'ML-1002'")
        for purchase in purchases[:2]:
            sale_id = purchase["sale_id"]
            snapshot = client.get("/api/v1/chats/chat-1", params={"sale_id": sale_id}).raise_for_status().json()
            expected = purchase | {"status": "CANCELADA" if sale_id == "ML-1002" else "ACTIVA"}
            assert snapshot["sale"] == expected


def test_queued_webhook_hides_legacy_tracking_status(tmp_path):
    store = Store(tmp_path / "app.db")
    store.initialize()
    with store.transaction() as conn:
        store.queue_delivery(conn, "previous-release", "webhook", WEBHOOK | {"sale_status": "ENTREGADA"})
    assert store.claim_outbox()["payload"] == WEBHOOK


def test_marketplace_authenticates_and_deduplicates_webhooks():
    with TestClient(app) as client:
        assert client.post("/webhook/messages", json=WEBHOOK).status_code == 401
        headers = {"X-Internal-Token": INTERNAL_TOKEN}
        first = client.post("/webhook/messages", json=WEBHOOK, headers=headers)
        duplicate = client.post("/webhook/messages", json=WEBHOOK, headers=headers)
        assert first.status_code == duplicate.status_code == 200
        assert first.json() == {"status": "accepted"}
        assert duplicate.json() == {"status": "duplicate"}


@pytest.mark.asyncio
async def test_webhook_notifies_only_its_chat():
    notifications = Notifications()
    first = notifications.subscribe("chat-1")
    other = notifications.subscribe("chat-2")
    try:
        assert await anext(first) == "event: sync\ndata: {}\n\n"
        assert await anext(other) == "event: sync\ndata: {}\n\n"
        payload = WebhookMessage.model_validate(WEBHOOK)
        assert notifications.publish(payload)
        assert not notifications.publish(payload)
        assert all(queue.empty() for queue in notifications.subscribers["chat-2"])
        assert await anext(first) == "event: sync\ndata: {}\n\n"
    finally:
        await first.aclose()
        await other.aclose()
    assert not notifications.subscribers
