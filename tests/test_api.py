import base64
import time
from contextlib import nullcontext
from urllib.parse import parse_qs, urlparse

import pytest
from fastapi.testclient import TestClient
from langchain_core.messages import AIMessage

from agent.api import create_app
from agent.config import Settings
from agent.contracts import MAX_EVENT_BYTES
from agent.runner import Runner
from agent.telemetry import TurnTrace, usage_details
from tests.support import ScriptedModel, call, png_attachment, reply


EVENT = {
    "kind": "message",
    "event_id": "event-1",
    "chat_id": "chat-1",
    "sale_id": "ML-1002",
    "message": "Hola, quisiera consultar por mi venta.",
}


def test_api_validates_scope_payload_and_idempotency(tmp_path):
    settings = Settings(db_path=tmp_path / "app.db")
    app = create_app(settings)
    path = "/api/v1/events"
    headers = {"X-Internal-Token": settings.internal_token}
    with TestClient(app) as api:
        assert api.post(path, json=EVENT).status_code == 401
        unknown = {**EVENT, "sale_id": "ML-inexistente"}
        assert api.post(path, json=unknown, headers=headers).status_code == 404
        invalid = {**EVENT, "image_base64": "SGVsbG8="}
        assert api.post(path, json=invalid, headers=headers).status_code == 422
        assert api.post(path, content=b"a" * (MAX_EVENT_BYTES + 1), headers=headers).status_code == 413

        accepted = api.post(path, json=EVENT, headers=headers)
        assert accepted.status_code == 202 and accepted.json()["status"] == "PENDING"
        duplicate = api.post(path, json=EVENT, headers=headers)
        assert duplicate.status_code == 200 and duplicate.json() == accepted.json()
        other_sale = {**EVENT, "event_id": "event-2", "sale_id": "ML-1003"}
        assert api.post(path, json=other_sale, headers=headers).status_code == 409


@pytest.mark.asyncio
async def test_review_email_links_are_authenticated_and_photo_is_ephemeral(tmp_path, monkeypatch):
    settings = Settings(db_path=tmp_path / "app.db", verdict_secret="dedicated-test-secret")
    app = create_app(settings)
    store = app.state.store
    headers = {"X-Internal-Token": settings.internal_token}
    encoded = png_attachment()
    event = {**EVENT, "message": "Llegó roto, adjunto foto.", "image_base64": encoded}
    sent = []

    def capture_mail(_settings, payload, **kwargs):
        sent.append((payload, kwargs))

    monkeypatch.setattr("agent.worker.send_mail", capture_mail)
    with TestClient(app, headers=headers) as api:
        monkeypatch.setattr("agent.worker.httpx.Client", lambda **kwargs: nullcontext(api))
        monkeypatch.setattr("agent.worker.httpx.delete", lambda url, headers, timeout: api.delete(url, headers=headers))
        assert api.post("/api/v1/events", json=event).status_code == 202
        job = store.claim()
        assert job["has_image"]
        image_url = f"/internal/images/{job['id']}"
        unauthenticated = api.get(image_url, headers={"X-Internal-Token": "wrong"})
        assert unauthenticated.status_code == 401

        model = ScriptedModel(replies=[
            call("consultar_estado_de_venta", sale_id=EVENT["sale_id"]),
            call("analizar_imagen_producto", sale_id=EVENT["sale_id"], chat_id=EVENT["chat_id"]),
            reply("Un operador va a revisar tu foto."),
        ])
        runner = Runner(store, settings, model=model)
        store.complete(job, await runner.run(job))
        assert api.get(image_url).status_code == 404

        assert len(sent) == 1
        payload, content = sent[0]
        assert content["attachment"] == (base64.b64decode(encoded), "image/png")
        ok_link, nok_link = [line.split(": ", 1)[1] for line in payload["text"].splitlines() if line.startswith(("OK", "NOK"))]
        ok_parts = urlparse(ok_link)
        forged = {key: values[0] for key, values in parse_qs(ok_parts.query).items()} | {"signature": "0" * 64}
        assert forged["review_id"] in payload["message_id"]
        assert api.get(ok_parts.path, params=forged).status_code == 403
        assert api.get(ok_link).status_code == 200
        assert api.get(ok_link).status_code == 200
        assert api.get(nok_link).status_code == 409

        verdict = store.claim()
        assert verdict["kind"] == "verdict" and verdict["verdict"] == "OK"
        with store.transaction(write=False) as connection:
            assert connection.execute("SELECT count(*) FROM jobs").fetchone()[0] == 2
            assert encoded not in "\n".join(connection.iterdump())


def test_readiness_and_eval_dashboard_metrics(tmp_path):
    app = create_app(Settings(db_path=tmp_path / "app.db"))
    with TestClient(app) as api:
        assert api.get("/healthz").status_code == 200
        assert api.get("/readyz").status_code == 503
        app.state.store.heartbeat()
        app.state.store.start_eval("suite-1", "deepseek-flash", "deepseek-flash", "prompt", "dataset", 1)
        app.state.store.record_eval("suite-1", "fixture", "passed", {"judgment": {
            "policy_score": 5, "clarity_score": 4, "tone_score": 5,
        }})
        assert api.get("/readyz").status_code == 200
        metrics = api.get("/metrics").text
        assert 'mengano_eval_cases{result="passed"} 1' in metrics
        assert 'mengano_eval_score{dimension="clarity"} 4.0' in metrics


def test_trace_api_correlates_tool_choices_and_accounts_for_usage(tmp_path):
    app = create_app(Settings(db_path=tmp_path / "app.db"))
    with TestClient(app) as api:
        headers = {"X-Internal-Token": "mengano-local-internal"}
        assert api.post("/api/v1/events", json=EVENT, headers=headers).status_code == 202
        store = app.state.store
        job = store.claim()
        trace_id = store.start_run(job, "prompt", "deepseek-flash", "tools", 0)
        trace = TurnTrace(store, trace_id, "deepseek-flash", billable=True)
        step = trace.model_call(time.monotonic(), "agent", AIMessage(
            content="", usage_metadata={"input_tokens": 100, "output_tokens": 10, "total_tokens": 110},
            response_metadata={"token_usage": {"prompt_cache_hit_tokens": 40}},
        ), tool_requests=[{"tool": "consultar_estado_de_venta", "tool_call_id": "call-1", "motivo": "Consultar el envío."}])
        trace.record("tool", tool="consultar_estado_de_venta", args={"sale_id": "ML-1002"}, result={"ok": True},
                     metadata={"model_step": step, "tool_call_id": "call-1", "motivo": "Consultar el envío."})
        trace.model_call(time.monotonic(), "repair", AIMessage(content=""))

        assert api.get(f"/api/v1/traces/{trace_id}").status_code == 401
        assert api.get("/api/v1/traces").status_code == 401
        listed = api.get("/api/v1/traces", params={"event_id": EVENT["event_id"]}, headers=headers).json()
        assert [run["trace_id"] for run in listed["traces"]] == [trace_id]
        lookup = api.get(f"/api/v1/traces/{trace_id}", headers=headers)
        assert lookup.headers["cache-control"] == "no-store"
        run = lookup.json()
        assert run["steps"][1]["metadata"]["model_step"] == run["steps"][0]["step_number"]
        assert run["steps"][1]["metadata"]["motivo"] == "Consultar el envío."
        assert run["usage"]["cached_tokens"] == 40 and run["usage"]["calls_without_cost"] == 1
        assert run["usage"]["cost_usd"] == pytest.approx(0.00003024)
        assert 'mengano_llm_calls_without_cost_total{source="chat"} 1' in api.get("/metrics").text
        assert "cost_usd" not in usage_details("alternate-model", 100, 10, 40)


def test_eval_reports_keep_history_and_budget_separately(tmp_path):
    app = create_app(Settings(db_path=tmp_path / "app.db"))
    with TestClient(app) as api:
        store = app.state.store
        headers = {"X-Internal-Token": "mengano-local-internal"}
        store.start_eval("suite-1", "deepseek-flash", "deepseek-v4-pro", "prompt", "dataset", 1)
        store.record_eval("suite-1", "fixture", "passed", {"agent_usage": {"cost_usd": 0.02},
                                                          "judge_usage": {"cost_usd": 0.01}})
        store.finish_eval("suite-1")
        store.start_eval("suite-2", "deepseek-flash", "deepseek-v4-pro", "prompt", "dataset", 2)
        store.record_eval("suite-2", "fixture", "error", {"judge_usage": {"cost_usd": 0.01, "calls_without_cost": 1}})
        assert api.get("/api/v1/evaluations/latest").status_code == 401
        latest = api.get("/api/v1/evaluations/latest", headers=headers).json()
        assert latest["id"] == "suite-2" and latest["cases"][0]["status"] == "error"
        assert api.get("/api/v1/evaluations/suite-1", headers=headers).json()["cases"][0]["status"] == "passed"
        metrics = api.get("/metrics").text
        assert 'mengano_eval_cases{result="pending"} 1' in metrics
        assert 'mengano_eval_cases{result="error"} 1' in metrics
        assert 'mengano_llm_cost_usd_total{source="eval_agent"} 0.02' in metrics
        assert 'mengano_llm_cost_usd_total{source="eval_judge"} 0.02' in metrics
