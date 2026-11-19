import json
import logging
import time
from uuid import uuid4

import httpx
from pydantic import ValidationError

logger = logging.getLogger(__name__)

# Peak USD per million tokens: uncached input, cached input, output.
# https://api-docs.deepseek.com/quick_start/pricing/
FLASH = (0.30, 0.006, 1.20)
PRO = (1.32, 0.044, 3.96)
PEAK_RATES = {
    "deepseek-flash": FLASH, "deepseek-v4-flash": FLASH, "deepseek-v4-flash-vision-exp": FLASH,
    "deepseek-v4.1-flash-1017": FLASH, "deepseek-v4-pro": PRO, "deepseek-v4-pro-0813": PRO,
}


class TurnError(RuntimeError):
    """The provider or agent could not complete the turn."""


def error_status(error: Exception) -> int | None:
    status = getattr(error, "status_code", None)
    if isinstance(error, httpx.HTTPStatusError):
        status = error.response.status_code
    return status if isinstance(status, int) else None


def safe_error(error: Exception) -> str:
    if isinstance(error, ValidationError):
        return json_text(error.errors(include_url=False, include_context=False, include_input=False))
    if isinstance(error, (TurnError, ValueError)):
        return str(error)[:500]
    status = error_status(error)
    return f"{type(error).__name__} HTTP {status}" if status else type(error).__name__


def json_text(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str, separators=(",", ":"))


def usage_details(model: str, inputs, outputs, cached, *, billable: bool = True) -> dict:
    counts = {"prompt_tokens": inputs, "completion_tokens": outputs, "cached_tokens": cached}
    if not isinstance(inputs, int) or not isinstance(outputs, int) or min(inputs, outputs) < 0:
        return {"usage_status": "usage_missing"} if billable else {"usage_status": "test", "cost_usd": 0.0}
    if not isinstance(cached, int) or not 0 <= cached <= inputs:
        counts["cached_tokens"] = None
    if not billable:
        return counts | {"usage_status": "test", "cost_usd": 0.0}
    if not (rates := PEAK_RATES.get(model.lower())):
        return counts | {"usage_status": "model_unpriced"}
    hits = counts["cached_tokens"] or 0
    cost = ((inputs - hits) * rates[0] + hits * rates[1] + outputs * rates[2]) / 1_000_000
    status = "cache_unknown" if counts["cached_tokens"] is None and inputs else "priced"
    return counts | {"usage_status": status, "cost_usd": cost}


def usage_totals(records: list[dict]) -> dict:
    return {
        "calls": len(records),
        "calls_without_cost": sum(record.get("cost_usd") is None for record in records),
        "cost_usd": sum(record.get("cost_usd") or 0 for record in records),
        **{key: sum(record.get(key) or 0 for record in records)
           for key in ("prompt_tokens", "completion_tokens", "cached_tokens")},
    }


class TurnTrace:
    def __init__(self, store, run_id: str, model: str, billable: bool):
        self.store = store
        self.run_id = run_id
        self.model = model
        self.billable = billable
        self.started_ns = time.time_ns()
        self.events = []

    def record(self, kind: str, **details) -> int:
        step = self.store.trace(self.run_id, kind, **details)
        self.events.append((kind, time.time_ns(), details))
        return step

    def model_call(self, started: float, phase: str, response=None, error=None, **metadata) -> int:
        meta = {"phase": phase, **metadata}
        details = {"latency_ms": (time.monotonic() - started) * 1_000, "metadata": meta}
        if error is not None:
            details.update(error=safe_error(error), status_code=error_status(error))
            meta["usage_status"] = "provider_error"
        else:
            response_metadata = getattr(response, "response_metadata", {}) or {}
            usage = getattr(response, "usage_metadata", None) or {}
            tokens = response_metadata.get("token_usage") or {}
            cached = (usage.get("input_token_details") or {}).get("cache_read")
            if cached is None:
                cached = tokens.get("prompt_cache_hit_tokens")
            observed_model = response_metadata.get("model_name") or self.model
            estimate = usage_details(observed_model, usage.get("input_tokens"), usage.get("output_tokens"),
                                     cached, billable=self.billable)
            details.update(estimate)
            meta.update(usage_status=details.pop("usage_status"), model=observed_model,
                        finish_reason=response_metadata.get("finish_reason"))
            if response_metadata.get("id"):
                meta["provider_response_id"] = response_metadata["id"]
        return self.record("model", **details)

    async def export(self, settings, error: str | None = None):
        if not (settings.langfuse_host and settings.langfuse_secret_key
                and (settings.langfuse_project_id or settings.langfuse_public_key)):
            return
        root = uuid4().hex[:16]
        spans = [self._span(root, "mengano-libre-turn", "agent", self.started_ns, time.time_ns(), {"error": error})]
        for kind, end_ns, details in self.events:
            start_ns = end_ns - int(details.get("latency_ms", 0) * 1_000_000)
            observation_type = {"tool": "tool", "model": "generation", "validation": "guardrail"}.get(kind, "span")
            span = self._span(uuid4().hex[:16], details.get("tool", kind), observation_type,
                              start_ns, end_ns, details)
            span["parentSpanId"] = root
            spans.append(span)
        body = {"resourceSpans": [{"scopeSpans": [{"scope": {"name": "mengano-libre"}, "spans": spans}]}]}
        auth = None
        headers = {}
        if settings.langfuse_project_id:
            headers = {
                "Authorization": f"Bearer {settings.langfuse_secret_key}",
                "langfuse-project-id": settings.langfuse_project_id,
                "x-langfuse-ingestion-version": "4",
            }
        else:
            auth = (settings.langfuse_public_key, settings.langfuse_secret_key)
        try:
            async with httpx.AsyncClient(timeout=2) as client:
                response = await client.post(f"{settings.langfuse_host.rstrip('/')}/api/public/otel/v1/traces",
                                             auth=auth, headers=headers, json=body)
                response.raise_for_status()
                payload = response.json() if response.content else {}
                partial = payload.get("partialSuccess") if isinstance(payload, dict) else None
                if isinstance(partial, dict) and int(partial.get("rejectedSpans", 0)):
                    raise ValueError("Langfuse rechazó observaciones")
        except (httpx.HTTPError, ValueError, TypeError) as failure:
            self.record("export", error=safe_error(failure), status_code=error_status(failure))
            logger.warning("No se pudo exportar la traza %s a Langfuse (%s)", self.run_id, safe_error(failure))
        else:
            self.record("export", result={"destination": "langfuse"})

    def _span(self, span_id, name, observation_type, start_ns, end_ns, details):
        meta = details.get("metadata", {})
        attributes = {
            "langfuse.trace.name": "mengano-libre-turn",
            "langfuse.observation.type": observation_type,
        }
        if observation_type == "generation":
            attributes["gen_ai.request.model"] = meta.get("model", self.model)
            usage = {label: details[key] for label, key in (
                ("input", "prompt_tokens"), ("output", "completion_tokens"), ("cache_read_input_tokens", "cached_tokens"),
            ) if details.get(key) is not None}
            if usage:
                attributes["langfuse.observation.usage_details"] = json_text(usage)
            if details.get("cost_usd") is not None:
                attributes["langfuse.observation.cost_details"] = json_text({"total": details["cost_usd"]})
        for key, value in meta.items():
            if value is not None:
                attributes[f"langfuse.observation.metadata.{key}"] = value if isinstance(value, str) else json_text(value)
        if details.get("error"):
            attributes["langfuse.observation.status_message"] = details["error"]
        return {"traceId": self.run_id, "spanId": span_id, "name": name, "kind": 1,
                "startTimeUnixNano": str(start_ns), "endTimeUnixNano": str(end_ns),
                "status": {"code": 2 if details.get("error") else 1},
                "attributes": [{"key": key, "value": {"stringValue": value}} for key, value in attributes.items()]}
