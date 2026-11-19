"""Serve the demo and bridge the browser to the agent API."""

from __future__ import annotations

import asyncio
import json
import os
from collections import OrderedDict
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from secrets import compare_digest
from typing import Annotated, Literal

import httpx
from fastapi import FastAPI, Header, HTTPException, Path as RoutePath, Query, Request
from fastapi.responses import FileResponse, JSONResponse, StreamingResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, ConfigDict, Field

STATIC = Path(__file__).with_name("static")
MAX_EVENT_BYTES = 7_100_000
IDENTIFIER = r"^[a-zA-Z0-9_.-]{1,128}$"
INTERNAL_TOKEN = os.getenv("INTERNAL_TOKEN", "mengano-local-internal")


class WebhookMessage(BaseModel):
    model_config = ConfigDict(extra="ignore", strict=True)

    delivery_id: str = Field(min_length=1, max_length=128)
    chat_id: str = Field(pattern=IDENTIFIER)
    sale_id: str = Field(pattern=IDENTIFIER)
    message: str
    sale_status: Literal["ACTIVA", "CANCELADA"]


class Notifications:
    def __init__(self) -> None:
        self.deliveries: OrderedDict[str, None] = OrderedDict()
        self.subscribers: dict[str, set[asyncio.Queue[None]]] = {}

    def publish(self, webhook: WebhookMessage) -> bool:
        if webhook.delivery_id in self.deliveries:
            return False
        self.deliveries[webhook.delivery_id] = None
        if len(self.deliveries) > 2_048:
            self.deliveries.popitem(last=False)
        for queue in self.subscribers.get(webhook.chat_id, ()):
            if queue.empty():
                queue.put_nowait(None)
        return True

    async def subscribe(self, chat_id: str) -> AsyncIterator[str]:
        queue: asyncio.Queue[None] = asyncio.Queue(maxsize=1)
        subscribers = self.subscribers.setdefault(chat_id, set())
        subscribers.add(queue)
        try:
            yield "event: sync\ndata: {}\n\n"
            while True:
                try:
                    await asyncio.wait_for(queue.get(), timeout=15)
                except TimeoutError:
                    yield ": keep-alive\n\n"
                else:
                    yield "event: sync\ndata: {}\n\n"
        finally:
            subscribers.remove(queue)
            if not subscribers:
                self.subscribers.pop(chat_id)


@asynccontextmanager
async def lifespan(app: FastAPI) -> AsyncIterator[None]:
    app.state.notifications = Notifications()
    async with httpx.AsyncClient(
        base_url=os.getenv("AGENT_API_URL", "http://127.0.0.1:8000"),
        headers={"X-Internal-Token": INTERNAL_TOKEN},
        timeout=10,
        trust_env=False,
    ) as client:
        app.state.agent_client = client
        yield


app = FastAPI(title="Mengano Libre", lifespan=lifespan, docs_url=None, redoc_url=None)
app.mount("/static", StaticFiles(directory=STATIC), name="static")


async def agent_request(request: Request, method: str, path: str, **kwargs) -> JSONResponse:
    try:
        response = await request.app.state.agent_client.request(method, path, **kwargs)
    except httpx.RequestError as error:
        raise HTTPException(503, "El servicio de soporte está temporalmente fuera de línea.") from error

    if response.is_success:
        return JSONResponse(response.json(), status_code=response.status_code)

    messages = {
        404: "No encontramos la venta o la conversación.",
        409: "La conversación cambió. Revisá la última actualización e intentá de nuevo.",
        413: "La imagen supera el tamaño permitido.",
        422: "Revisá el mensaje o el formato de la imagen e intentá de nuevo.",
        429: "El servicio está ocupado. Volvé a intentar en unos segundos.",
        503: "El asistente no está disponible en este momento.",
    }
    status = response.status_code if response.status_code in messages else 502
    raise HTTPException(status, messages.get(status, "No pudimos comunicarnos con el asistente."))


@app.get("/", include_in_schema=False)
async def index() -> FileResponse:
    return FileResponse(STATIC / "index.html", headers={"Cache-Control": "no-cache"})


@app.get("/healthz", include_in_schema=False)
async def health() -> dict[str, str]:
    return {"status": "ok"}


@app.get("/api/sales")
async def sales(request: Request) -> JSONResponse:
    return await agent_request(request, "GET", "/api/v1/sales")


@app.get("/api/status")
async def status(request: Request) -> dict[str, bool]:
    try:
        response = await request.app.state.agent_client.get("/readyz", timeout=3)
    except httpx.RequestError:
        return {"agent_ready": False}
    return {"agent_ready": response.is_success}


@app.get("/api/chats/{chat_id}")
async def chat(
    request: Request,
    chat_id: Annotated[str, RoutePath(pattern=IDENTIFIER)],
    sale_id: Annotated[str, Query(pattern=IDENTIFIER)],
) -> JSONResponse:
    return await agent_request(request, "GET", f"/api/v1/chats/{chat_id}", params={"sale_id": sale_id})


@app.post("/api/events")
async def event(request: Request) -> JSONResponse:
    if request.headers.get("Content-Type", "").split(";", 1)[0].strip().lower() != "application/json":
        raise HTTPException(415, "El mensaje debe enviarse en formato JSON.")
    payload = bytearray()
    async for chunk in request.stream():
        if len(payload) + len(chunk) > MAX_EVENT_BYTES:
            raise HTTPException(413, "La imagen supera el tamaño permitido.")
        payload.extend(chunk)
    try:
        body = json.loads(payload)
    except (ValueError, UnicodeDecodeError) as error:
        raise HTTPException(422, "No pudimos leer el mensaje.") from error
    if not isinstance(body, dict) or body.get("kind") != "message":
        raise HTTPException(422, "El marketplace solo admite mensajes del comprador.")
    return await agent_request(request, "POST", "/api/v1/events", json=body)


@app.get("/api/live/{chat_id}")
async def live(
    request: Request,
    chat_id: Annotated[str, RoutePath(pattern=IDENTIFIER)],
) -> StreamingResponse:
    return StreamingResponse(
        request.app.state.notifications.subscribe(chat_id),
        media_type="text/event-stream",
        headers={"Cache-Control": "no-cache", "X-Accel-Buffering": "no"},
    )


@app.post("/webhook/messages")
async def webhook(
    request: Request,
    event: WebhookMessage,
    x_internal_token: Annotated[str | None, Header()] = None,
) -> dict[str, str]:
    if not x_internal_token or not compare_digest(x_internal_token.encode(), INTERNAL_TOKEN.encode()):
        raise HTTPException(401, "Credenciales de servicio inválidas.")
    accepted = request.app.state.notifications.publish(event)
    return {"status": "accepted" if accepted else "duplicate"}
