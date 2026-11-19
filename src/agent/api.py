import asyncio
import hmac
from contextlib import asynccontextmanager, suppress
from typing import Annotated

from fastapi import Depends, FastAPI, Header, HTTPException, Query, Request, Response
from fastapi.responses import HTMLResponse
from pydantic import TypeAdapter, ValidationError

from .config import Settings
from .contracts import MAX_EVENT_BYTES, Event, Identifier, MessageEvent, Purchase, Verdict
from .db import Conflict, Store, UnknownSale
from .domain import verdict_signature
from .images import ImageVault, decode_image
from .metrics import render_metrics
from .telemetry import usage_totals

event_adapter = TypeAdapter(Event)


async def read_event(request: Request) -> Event:
    body = bytearray()
    async for chunk in request.stream():
        if len(body) + len(chunk) > MAX_EVENT_BYTES:
            raise HTTPException(413, "El mensaje o adjunto supera el tamaño permitido.")
        body.extend(chunk)
    try:
        return event_adapter.validate_json(body)
    except ValidationError as exc:
        raise HTTPException(422, exc.errors(include_url=False, include_context=False, include_input=False)) from exc


async def expire_images(vault: ImageVault) -> None:
    while True:
        await asyncio.sleep(60)
        vault.expire()


def token_matches(supplied: str, expected: str) -> bool:
    return hmac.compare_digest(supplied.encode(), expected.encode())


def create_app(settings: Settings | None = None) -> FastAPI:
    settings = settings or Settings.load()
    store = Store(settings.db_path)
    vault = ImageVault()

    @asynccontextmanager
    async def lifespan(_app):
        store.initialize()
        cleanup = asyncio.create_task(expire_images(vault))
        try:
            yield
        finally:
            cleanup.cancel()
            with suppress(asyncio.CancelledError):
                await cleanup

    app = FastAPI(title="Mengano Libre · Agente de posventa", version="1.0.0", lifespan=lifespan)
    app.state.store = store

    def internal(x_internal_token: Annotated[str, Header()] = ""):
        if not token_matches(x_internal_token, settings.internal_token):
            raise HTTPException(401, "Credenciales de servicio inválidas.")

    def check_verdict(review_id, chat_id, sale_id, verdict, signature):
        expected = verdict_signature(settings.verdict_secret, review_id, chat_id, sale_id, verdict)
        if not token_matches(signature, expected):
            raise HTTPException(403, "El enlace de revisión es inválido.")
        try:
            return store.enqueue_verdict(review_id, chat_id, sale_id, verdict)
        except LookupError as exc:
            raise HTTPException(404, str(exc)) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.get("/healthz")
    def healthy():
        return {"status": "ok"}

    @app.get("/readyz")
    def ready():
        if not store.worker_ready():
            raise HTTPException(503, "El worker todavía no está disponible.")
        return {"status": "ready"}

    @app.get("/metrics", include_in_schema=False)
    def metrics():
        return Response(render_metrics(store), media_type="text/plain; version=0.0.4")

    @app.get("/api/v1/traces", dependencies=[Depends(internal)])
    def traces(response: Response, event_id: Annotated[Identifier | None, Query()] = None,
               chat_id: Annotated[Identifier | None, Query()] = None, limit: Annotated[int, Query(ge=1, le=100)] = 20):
        response.headers["Cache-Control"] = "no-store"
        return {"traces": store.list_runs(event_id, chat_id, limit)}

    @app.get("/api/v1/traces/{trace_id}", dependencies=[Depends(internal)])
    def trace(trace_id: Identifier, response: Response):
        run = store.read_trace(trace_id)
        if run is None:
            raise HTTPException(404, "No se encontró la traza.")
        response.headers["Cache-Control"] = "no-store"
        run["usage"] = usage_totals([step for step in run["steps"] if step["kind"] == "model"])
        return run

    @app.get("/api/v1/evaluations/{suite_id}", dependencies=[Depends(internal)])
    def evaluations(suite_id: Identifier, response: Response):
        suite = store.read_eval(suite_id)
        if suite is None:
            raise HTTPException(404, "No se encontró la evaluación.")
        response.headers["Cache-Control"] = "no-store"
        return suite

    @app.get("/api/v1/sales", dependencies=[Depends(internal)])
    def sales() -> dict[str, list[Purchase]]:
        return {"sales": [Purchase.from_tracking(sale) for sale in store.sales()]}

    @app.get("/api/v1/chats/{chat_id}", dependencies=[Depends(internal)])
    def chat(chat_id: Identifier, sale_id: Annotated[Identifier, Query()]):
        try:
            snapshot = store.snapshot(chat_id, sale_id)
            snapshot["sale"] = Purchase.from_tracking(snapshot["sale"])
            return snapshot
        except UnknownSale as exc:
            raise HTTPException(404, str(exc)) from exc
        except Conflict as exc:
            raise HTTPException(409, str(exc)) from exc

    @app.post(
        "/api/v1/events", dependencies=[Depends(internal)], status_code=202,
        responses={200: {"description": "Evento ya recibido"}},
        openapi_extra={"requestBody": {"required": True, "content": {
            "application/json": {"schema": {
                "oneOf": [event_adapter.json_schema()["$defs"][name] for name in ("MessageEvent", "VerdictEvent")],
            }},
        }}},
    )
    async def ingest(request: Request, response: Response, x_verdict_signature: Annotated[str, Header()] = ""):
        event = await read_event(request)
        if isinstance(event, MessageEvent):
            try:
                existing = store.existing_message(event)
                if existing:
                    response.status_code = 200
                    return {"event_id": event.event_id, "status": existing["status"]}
                photo = decode_image(event.image_base64) if event.image_base64 is not None else None
                if photo and not vault.can_hold(photo):
                    raise HTTPException(503, "La bandeja de adjuntos está ocupada. Reintentá en un momento.")
                job, created = store.enqueue_message(event, has_image=photo is not None)
                if created and photo:
                    vault.put(job["id"], photo)
            except UnknownSale as exc:
                raise HTTPException(404, str(exc)) from exc
            except Conflict as exc:
                raise HTTPException(409, str(exc)) from exc
            except ValueError as exc:
                raise HTTPException(422, str(exc)) from exc
        else:
            job, created = check_verdict(event.review_id, event.chat_id, event.sale_id, event.verdict, x_verdict_signature)
        response.status_code = 202 if created else 200
        return {"event_id": job["event_id"], "status": job["status"]}

    @app.get("/api/v1/admin/verdict", response_class=HTMLResponse)
    def admin_verdict(
        review_id: Annotated[Identifier, Query()], chat_id: Annotated[Identifier, Query()],
        sale_id: Annotated[Identifier, Query()], verdict: Verdict,
        signature: Annotated[str, Query(min_length=64, max_length=64)],
    ):
        _, created = check_verdict(review_id, chat_id, sale_id, verdict, signature)
        message = "La revisión se registró. El agente va a responder al comprador." if created else "La revisión ya estaba registrada."
        return HTMLResponse(
            '<!doctype html><html lang="es"><meta charset="utf-8"><title>Mengano Libre</title>'
            f"<main><h1>Revisión de producto</h1><p>{message}</p></main></html>",
            headers={"Cache-Control": "no-store", "Referrer-Policy": "no-referrer"},
        )

    @app.get("/internal/images/{job_id}", dependencies=[Depends(internal)], include_in_schema=False)
    async def image_bytes(job_id: int):
        photo = vault.get(job_id)
        if not photo:
            raise HTTPException(404, "Adjunto no disponible.")
        return Response(photo.body, media_type=photo.media_type, headers={"Cache-Control": "no-store"})

    @app.delete("/internal/images/{job_id}", dependencies=[Depends(internal)], status_code=204, include_in_schema=False)
    async def remove_image(job_id: int):
        vault.remove(job_id)
        return Response(status_code=204)

    return app


app = create_app()
