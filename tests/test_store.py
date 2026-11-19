import time

import pytest

from agent.contracts import AgentOutput, MessageEvent
from agent.db import Conflict, Store


@pytest.fixture
def store(tmp_path):
    storage = Store(tmp_path / "app.db")
    storage.initialize()
    return storage


def event(event_id, chat_id="chat-1", sale_id="ML-1002", message="Quiero devolver esta compra.", **kwargs):
    return MessageEvent(event_id=event_id, chat_id=chat_id, sale_id=sale_id, message=message, **kwargs)


def test_store_deduplicates_queued_running_and_completed_events(store):
    message = event("event-1")
    first, created = store.enqueue_message(message, has_image=False)
    assert created
    for status in ("PENDING", "RUNNING", "DONE"):
        current, created = store.enqueue_message(message, has_image=False)
        assert not created and current["id"] == first["id"] and current["status"] == status
        if status == "PENDING":
            running = store.claim()
        elif status == "RUNNING":
            store.complete(running, AgentOutput(message="La consulta quedó respondida."))
    with store.transaction(write=False) as connection:
        assert connection.execute("PRAGMA journal_mode").fetchone()[0] == "wal"
        assert connection.execute("SELECT count(*) FROM messages").fetchone()[0] == 2
        assert connection.execute("SELECT count(*) FROM outbox").fetchone()[0] == 1


def test_delayed_retry_unblocks_other_chat_and_expired_lease_is_reclaimed(store):
    first, _ = store.enqueue_message(event("event-1"), has_image=False)
    same_chat, _ = store.enqueue_message(event("event-2"), has_image=False)
    other_chat, _ = store.enqueue_message(event("event-3", chat_id="chat-2"), has_image=False)
    claimed = store.claim()
    assert claimed["id"] == first["id"]
    store.retry(claimed, "HTTP 429", delay_seconds=300)
    other = store.claim()
    assert other["id"] == other_chat["id"]
    store.complete(other, AgentOutput(message="Consulta respondida."))
    assert store.claim() is None

    with store.transaction() as connection:
        connection.execute("UPDATE jobs SET next_retry_at = ? WHERE id = ?", (time.time() - 1, first["id"]))
    retry = store.claim()
    assert retry["id"] == first["id"] and retry["attempt"] == 2 and retry["first_failed_at"]
    with store.transaction() as connection:
        connection.execute("UPDATE jobs SET lease_until = ? WHERE id = ?", (time.time() - 1, first["id"]))
    recovered = store.claim()
    assert recovered["id"] == first["id"] and recovered["attempt"] == 3
    store.complete(retry, AgentOutput(message="Respuesta de un worker vencido."))
    assert store.claim() is None
    store.complete(recovered, AgentOutput(message="Respuesta del worker activo."))
    assert store.claim()["id"] == same_chat["id"]


def test_consent_is_scoped_to_the_proposal_and_sale(store):
    store.enqueue_message(event("event-1"), has_image=False)
    store.complete(store.claim(), AgentOutput(message="¿Confirmás la devolución?", proposal="confirm_return"))
    proposal = store.snapshot("chat-1", "ML-1002")["active_proposal"]
    with pytest.raises(Conflict):
        store.enqueue_message(event("event-2", action="confirm", proposal_id="stale"), has_image=False)
    with pytest.raises(Conflict):
        store.enqueue_message(event("event-2", sale_id="ML-1004"), has_image=False)

    ambiguous, _ = store.enqueue_message(event("event-3", message="Dijiste que basta con poner sí?"), has_image=False)
    assert ambiguous["action"] is None
    plain, _ = store.enqueue_message(event("event-4", message="Sí, confirmo la devolución."), has_image=False)
    assert plain["action"] == "confirm" and plain["proposal_id"] == proposal["id"]


def test_existing_traces_survive_schema_upgrade(store):
    store.enqueue_message(event("event-1"), has_image=False)
    job = store.claim()
    trace_id = store.start_run(job, "v1", "deepseek-flash", "tools", 0)
    store.trace(trace_id, "model", prompt_tokens=10, cost_usd=0.002)
    with store.transaction() as conn:
        conn.execute("ALTER TABLE traces DROP COLUMN metadata")
        conn.execute("ALTER TABLE traces DROP COLUMN created_at")
        conn.execute("ALTER TABLE runs DROP COLUMN context")
        conn.execute("ALTER TABLE runs DROP COLUMN attempt")

    store.initialize()
    store.initialize()
    stored = store.read_trace(trace_id)
    assert stored["attempt"] is None and stored["steps"][0]["cost_usd"] == 0.002
    store.trace(trace_id, "validation", metadata={"source": "new"})
    assert store.read_trace(trace_id)["steps"][-1]["metadata"] == {"source": "new"}
