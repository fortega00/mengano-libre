import json
import time
from dataclasses import replace
from datetime import UTC, datetime, timedelta

import httpx
import pytest
from langchain_core.messages import AIMessage

from agent.config import Settings
from agent.contracts import AgentOutput, MessageEvent
from agent.db import Store
from agent.domain import eligibility
from agent.policy import EFFECTS, TRACK
from agent.runner import Runner, TurnError
from agent.telemetry import TurnTrace
from agent.worker import RETRY_WINDOW_SECONDS, Worker
from tests.support import ScriptedModel, call, reply


@pytest.fixture
def agent(tmp_path):
    settings = Settings(db_path=tmp_path / "app.db")
    store = Store(settings.db_path)
    store.initialize()
    return settings, store


def message(store, event_id, text, sale_id="ML-1002", chat_id="chat-1", image=False, **fields):
    store.enqueue_message(
        MessageEvent(event_id=event_id, sale_id=sale_id, chat_id=chat_id, message=text, **fields),
        has_image=image,
    )


@pytest.mark.parametrize(("days", "allowed"), [(0, True), (30, True), (31, False)])
def test_eligibility_uses_inclusive_day_limit(days, allowed):
    now = datetime(2026, 12, 10, 12, tzinfo=UTC)
    sale = {"status": "ENTREGADA", "delivered_at": (now - timedelta(days=days)).isoformat()}
    assert eligibility(sale, now=now)["eligible"] is allowed


@pytest.mark.asyncio
async def test_tracking_in_transit_preserves_null_delivery_date(agent):
    settings, store = agent
    sale_id = "ML-1001"
    model = ScriptedModel(replies=[
        call("consultar_estado_de_venta", sale_id=sale_id),
        reply("El paquete está en el centro de distribución de Rosario."),
    ])
    message(store, "tracking-1", "¿Dónde está el paquete?", sale_id=sale_id)
    await Runner(store, settings, model=model).run(store.claim())
    with store.transaction(write=False) as connection:
        row = connection.execute("SELECT result, error FROM traces WHERE kind = 'tool'").fetchone()
    assert row["error"] is None
    tracking = json.loads(row["result"])["tracked"]
    assert tracking["delivered_at"] is None
    assert tracking["status"] == "EN_CAMINO"


@pytest.mark.asyncio
async def test_return_requires_consent_and_retries_structured_output(agent):
    settings, store = agent
    sale_id, chat_id = "ML-1002", "chat-1"
    args = {"sale_id": sale_id, "chat_id": chat_id, "summary": "El comprador se arrepintió."}
    model = ScriptedModel(replies=[
        call("consultar_estado_de_venta", sale_id=sale_id),
        call("iniciar_devolucion", **args),
        AIMessage(content="Esto no es JSON"),
        reply("Podés devolverla. ¿Confirmás que querés iniciar la devolución?", "confirm_return"),
        call("consultar_estado_de_venta", sale_id=sale_id),
        call("iniciar_devolucion", **args),
    ])
    runner = Runner(store, settings, model=model)

    message(store, "event-1", "Quiero devolverlo.")
    first = store.claim()
    store.complete(first, await runner.run(first))
    before = store.snapshot(chat_id, sale_id)
    assert before["sale"]["status"] == "ENTREGADA"
    assert before["active_proposal"]["kind"] == "confirm_return"

    message(store, "event-2", "Sí", action="confirm", proposal_id=before["active_proposal"]["id"])
    second = store.claim()
    store.complete(second, await runner.run(second))
    snapshot = store.snapshot(chat_id, sale_id)
    assert snapshot["sale"]["status"] == "CANCELADA"
    assert snapshot["active_proposal"] is None
    assert not model.replies

    with store.transaction(write=False) as connection:
        deliveries = connection.execute("SELECT payload FROM outbox WHERE kind = 'smtp'").fetchall()
        assert len(deliveries) == 1
        assert args["summary"] in json.loads(deliveries[0][0])["text"]
        attempts = connection.execute("SELECT args, result FROM traces WHERE tool = 'iniciar_devolucion' ORDER BY rowid").fetchall()
        assert [(json.loads(row["args"]), json.loads(row["result"])["ok"]) for row in attempts] == [
            (args, False), (args, True),
        ]
        assert connection.execute("SELECT count(*) FROM traces WHERE kind = 'validation' AND error IS NOT NULL").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_malformed_structured_output_stops_after_three_corrections(agent):
    settings, store = agent
    model = ScriptedModel(replies=[AIMessage(content="sin JSON")] * 5)
    runner = Runner(store, settings, model=model)
    message(store, "event-1", "Hola")
    with pytest.raises(TurnError):
        await runner.run(store.claim())
    assert len(model.replies) == 1


@pytest.mark.asyncio
async def test_tool_batch_is_blocked_even_when_the_buyer_confirmed(agent):
    settings, store = agent
    sale_id, chat_id = "ML-1002", "chat-1"
    message(store, "request", "Quiero devolverlo.")
    store.complete(store.claim(), AgentOutput(message="¿Confirmás la devolución?", proposal="confirm_return"))
    proposal = store.snapshot(chat_id, sale_id)["active_proposal"]
    message(store, "confirm", "Sí", action="confirm", proposal_id=proposal["id"])
    lookup = call(TRACK, sale_id=sale_id, motivo="Revalidar la venta confirmada.")
    effect = call(EFFECTS["confirm_return"], sale_id=sale_id, chat_id=chat_id,
                  summary="Devolución confirmada.", motivo="Ejecutar la devolución confirmada y revalidada.")
    model = ScriptedModel(replies=[
        AIMessage(content="", tool_calls=lookup.tool_calls + effect.tool_calls), lookup, effect,
    ])
    job = store.claim()
    store.complete(job, await Runner(store, settings, model=model).run(job))
    trace_id = store.list_runs("confirm", chat_id, 1)[0]["trace_id"]
    trace = store.read_trace(trace_id)
    steps = [step for step in trace["steps"] if step["kind"] == "tool"]
    assert [step["metadata"]["outcome"] for step in steps] == ["blocked", "blocked", "executed", "executed"]
    assert {step["result"]["reason"] for step in steps[:2]} == {"one_tool_per_step"}
    approved = steps[-1]["metadata"]
    assert approved["evidence"]["validated_action"] == "confirm"
    assert approved["evidence"]["tracking_step"] == steps[-2]["step_number"]
    assert approved["motivo"] == "Ejecutar la devolución confirmada y revalidada."
    assert len([step for step in trace["steps"] if step["kind"] == "model"]) == 3
    assert trace["steps"][-1]["result"] == {"status": "DONE"}
    assert store.snapshot(chat_id, sale_id)["sale"]["status"] == "CANCELADA"


@pytest.mark.asyncio
async def test_output_repair_disables_tool_calls_and_requires_a_nonblank_motive(agent):
    settings, store = agent
    sale_id = "ML-1001"
    model = ScriptedModel(replies=[
        call(TRACK, sale_id=sale_id, motivo="   "),
        call(TRACK, sale_id=sale_id, motivo="Leer la última ubicación pedida."),
        AIMessage(content="sin JSON"),
        call(TRACK, sale_id=sale_id, motivo="Repetir lectura durante la corrección."),
        reply("La última ubicación reportada es el centro de distribución de Rosario."),
    ])
    message(store, "tracking", "¿Dónde está el paquete?", sale_id=sale_id)
    await Runner(store, settings, model=model).run(store.claim())
    trace = store.read_trace(store.list_runs("tracking", "chat-1", 1)[0]["trace_id"])
    tools = [step["metadata"] for step in trace["steps"] if step["kind"] == "tool"]
    assert [step["outcome"] for step in tools] == ["invalid_arguments", "executed", "blocked"]
    assert tools[-1]["blocked_by"] == "output_repair_only"
    assert not model.replies


@pytest.mark.asyncio
@pytest.mark.parametrize(("verdict", "resolution"), [("OK", "cupón"), ("OK", "devolución"), ("NOK", None)])
async def test_review_verdict_and_explicit_compensation_choices(agent, verdict, resolution):
    settings, store = agent
    sale_id, chat_id = "ML-1004", "chat-1"
    case_ids = {"sale_id": sale_id, "chat_id": chat_id}
    reviews = []

    def capture_review(_job, review_id):
        reviews.append(review_id)
        return True

    responses = [
        call("consultar_estado_de_venta", sale_id=sale_id),
        call("analizar_imagen_producto", **case_ids),
        reply("Un operador va a revisar la foto."),
        call("consultar_estado_de_venta", sale_id=sale_id),
    ]
    if verdict == "OK":
        responses.append(reply("Un operador revisó la foto."))
        responses.append(reply("¿Aceptás un cupón de $5?", "accept_coupon"))
    else:
        responses.extend([
            reply("¿Aceptás un cupón de $5?", "accept_coupon"),
            reply("¿Confirmás que querés devolverlo?", "confirm_return"),
            reply("La revisión no confirmó el daño. Podés solicitar una devolución estándar."),
        ])
    if resolution == "cupón":
        responses.append(call("generar_cupon", **case_ids, amount=5.0))
    elif resolution == "devolución":
        responses.extend([
            call("consultar_estado_de_venta", sale_id=sale_id),
            call("consultar_estado_de_venta", sale_id=sale_id),
            call("iniciar_devolucion", **case_ids, summary="Daño confirmado y cupón rechazado."),
        ])

    model = ScriptedModel(replies=responses)
    runner = Runner(store, settings, model=model, review_sender=capture_review)

    async def advance():
        job = store.claim()
        result = await runner.run(job)
        store.complete(job, result)
        return store.snapshot(chat_id, sale_id)

    message(store, "event-1", "Llegó roto, mando foto.", **case_ids, image=True)
    first = await advance()
    assert len(reviews) == 1 and first["active_proposal"] is None
    assert first["sale"]["status"] == "ENTREGADA" and not first["coupons"]

    store.enqueue_verdict(reviews[0], chat_id, sale_id, verdict)
    after_verdict = await advance()
    proposal = after_verdict["active_proposal"]
    assert not after_verdict["coupons"]
    if verdict == "NOK":
        assert proposal is None
        assert "devolución estándar" in after_verdict["messages"][-1]["text"]
    else:
        assert proposal["kind"] == "accept_coupon"
        action = "confirm" if resolution == "cupón" else "decline"
        message(store, "event-2", "Sí" if action == "confirm" else "No", **case_ids,
                action=action, proposal_id=proposal["id"])
        after_action = await advance()
        assert after_action["sale"]["status"] == "ENTREGADA"
        if resolution == "cupón":
            assert len(after_action["coupons"]) == 1 and after_action["coupons"][0]["amount"] == 5.0
        else:
            assert after_action["coupons"] == []
            request = after_action["active_proposal"]
            assert request["kind"] == "confirm_return"
            message(store, "event-3", "Sí, confirmo", **case_ids, action="confirm", proposal_id=request["id"])
            assert (await advance())["sale"]["status"] == "CANCELADA"
    assert not model.replies


@pytest.mark.asyncio
async def test_worker_retries_transient_failure_and_hands_off_at_deadline(agent, monkeypatch):
    settings, store = agent
    mailed = []
    webhooks = []

    class FailingRunner:
        calls = 0

        async def run(self, _job):
            self.calls += 1
            raise httpx.ConnectError("provider offline")

    def forward(request):
        webhooks.append(json.loads(request.content))
        assert request.headers["X-Internal-Token"] == settings.internal_token
        return httpx.Response(200)

    monkeypatch.setattr("agent.worker.send_mail", lambda _settings, payload: mailed.append(payload))
    message(store, "event-1", "¿Dónde está mi compra?")
    runner = FailingRunner()
    async with httpx.AsyncClient(transport=httpx.MockTransport(forward)) as http:
        worker = Worker(store, settings, runner=runner, http=http)
        assert await worker.process_once()
        with store.transaction() as connection:
            row = connection.execute("SELECT status, first_failed_at, next_retry_at FROM jobs").fetchone()
            assert row["status"] == "PENDING" and row["next_retry_at"] > row["first_failed_at"]
            connection.execute(
                "UPDATE jobs SET first_failed_at = ?, next_retry_at = ?",
                (time.time() - RETRY_WINDOW_SECONDS - 5, time.time() - 1),
            )
        assert await worker.process_once()
        assert runner.calls == 1
        while await worker.process_once():
            pass

    snapshot = store.snapshot("chat-1", "ML-1002")
    number = snapshot["ticket_number"]
    assert number and number in snapshot["messages"][-1]["text"]
    assert len(mailed) == len(webhooks) == 1
    assert webhooks[0]["ticket_number"] == number
    with store.transaction(write=False) as connection:
        assert connection.execute("SELECT status FROM jobs").fetchone()[0] == "NEEDS_HUMAN"


@pytest.mark.asyncio
async def test_langfuse_export_keeps_trace_id_and_records_partial_rejection(agent, monkeypatch):
    settings, store = agent
    message(store, "event-1", "Hola")
    trace_id = store.start_run(store.claim(), "prompt", "deepseek-flash", "tools", 0)
    trace = TurnTrace(store, trace_id, "deepseek-flash", billable=True)
    trace.model_call(time.monotonic(), "agent", AIMessage(
        content="", usage_metadata={"input_tokens": 20, "output_tokens": 10, "total_tokens": 30},
    ))
    client = httpx.AsyncClient

    def ingest(request):
        assert request.url.path == "/api/public/otel/v1/traces"
        assert request.headers["Authorization"] == "Bearer secret"
        assert request.headers["langfuse-project-id"] == "test-project"
        spans = json.loads(request.content)["resourceSpans"][0]["scopeSpans"][0]["spans"]
        assert len(spans) == 2
        assert all(span["traceId"] == trace_id for span in spans)
        attributes = {item["key"] for item in spans[1]["attributes"]}
        assert "langfuse.observation.usage_details" in attributes
        assert "langfuse.observation.cost_details" in attributes
        return httpx.Response(200, json={"partialSuccess": {"rejectedSpans": 1}})

    monkeypatch.setattr("agent.telemetry.httpx.AsyncClient", lambda **kwargs: client(
        **kwargs, transport=httpx.MockTransport(ingest),
    ))
    await trace.export(replace(settings, langfuse_host="https://langfuse.test",
                               langfuse_project_id="test-project", langfuse_secret_key="secret"))
    export = store.read_trace(trace_id)["steps"][-1]
    assert export["kind"] == "export" and export["error"] == "Langfuse rechazó observaciones"
