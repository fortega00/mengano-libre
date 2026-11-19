from __future__ import annotations

import asyncio
import html
import logging
import random
import smtplib
import sqlite3
import time
from datetime import datetime
from email.message import EmailMessage
from urllib.parse import urlencode

import httpx
from openai import APIConnectionError

from .config import Settings
from .db import Store
from .domain import Domain, verdict_signature
from .runner import PROMPT_VERSION, SKILLS_VERSION, Runner
from .telemetry import error_status, safe_error

logger = logging.getLogger(__name__)
RETRY_WINDOW_SECONDS = 3 * 60 * 60
INTERNAL_TOKEN_HEADER = "X-Internal-Token"


def send_mail(settings, payload, *, attachment=None, html_body=None) -> None:
    message = EmailMessage()
    message["From"] = settings.smtp_from
    message["To"] = settings.smtp_to
    message["Subject"] = payload["subject"]
    message_id = payload["message_id"].strip("<>")
    message["Message-ID"] = f"<{message_id}>"
    message.set_content(payload["text"])
    if html_body:
        message.add_alternative(html_body, subtype="html")
    if attachment:
        data, media_type = attachment
        subtype = {"image/png": "png", "image/jpeg": "jpeg"}[media_type]
        message.add_attachment(data, maintype="image", subtype=subtype, filename=f"producto.{subtype}")
    with smtplib.SMTP(settings.smtp_host, settings.smtp_port, timeout=10) as smtp:
        smtp.send_message(message)


def send_review(settings, job, review_id: str) -> bool:
    photo_url = f"{settings.agent_api_url.rstrip('/')}/internal/images/{job['id']}"
    headers = {INTERNAL_TOKEN_HEADER: settings.internal_token}
    with httpx.Client(timeout=10) as client:
        photo = client.get(photo_url, headers=headers)
        if photo.status_code == 404:
            return False
        photo.raise_for_status()
        links = {}
        for verdict, label in (("OK", "OK - Producto roto"), ("NOK", "NOK - Producto sano")):
            signature = verdict_signature(settings.verdict_secret, review_id, job["chat_id"], job["sale_id"], verdict)
            query = urlencode({"review_id": review_id, "chat_id": job["chat_id"], "sale_id": job["sale_id"],
                               "verdict": verdict, "signature": signature})
            links[label] = f"{settings.public_agent_url.rstrip('/')}/api/v1/admin/verdict?{query}"
        subject = f"Mengano Libre | Revisión de foto {review_id}"
        text = "Revisá la foto adjunta y registrá un veredicto:\n\n"
        text += "\n".join(f"{label}: {url}" for label, url in links.items())
        link_elements = "".join(f'<li><a href="{html.escape(url, quote=True)}">{label}</a></li>'
                                for label, url in links.items())
        send_mail(settings, {"subject": subject, "text": text, "message_id": f"review-{review_id}@mengano-libre.local"},
                  attachment=(photo.content, photo.headers["content-type"].split(";", 1)[0]),
                  html_body=f"<p>Revisá la foto adjunta y registrá un veredicto.</p><ul>{link_elements}</ul>")
        return True


def delete_review(settings, job) -> bool:
    photo_url = f"{settings.agent_api_url.rstrip('/')}/internal/images/{job['id']}"
    try:
        cleanup = httpx.delete(photo_url, headers={INTERNAL_TOKEN_HEADER: settings.internal_token}, timeout=5)
        if cleanup.status_code != 404:
            cleanup.raise_for_status()
    except httpx.HTTPError as error:
        logger.warning("No se pudo liberar el adjunto del turno %s (%s)", job["id"], safe_error(error))
        return False
    return True


def retry_delay(attempt: int) -> float:
    ceiling = min(300, 5 * 2 ** min(max(attempt - 1, 0), 6))
    return random.uniform(ceiling / 2, ceiling)


def is_transient(error: Exception) -> bool:
    if isinstance(error, smtplib.SMTPResponseException):
        return 400 <= error.smtp_code < 500
    if isinstance(error, sqlite3.OperationalError):
        return error.sqlite_errorcode & 0xFF in (sqlite3.SQLITE_BUSY, sqlite3.SQLITE_LOCKED)
    status = error_status(error)
    if status is not None:
        return status in (408, 429) or 500 <= status < 600
    return isinstance(error, (APIConnectionError, httpx.RequestError, OSError, smtplib.SMTPServerDisconnected))


def retry_deadline(job, now: float) -> float:
    first_failed = job.get("first_failed_at")
    if isinstance(first_failed, str):
        first_failed = datetime.fromisoformat(first_failed).timestamp()
    return (now if first_failed is None else first_failed) + RETRY_WINDOW_SECONDS


class Worker:
    def __init__(self, store, settings, runner=None, http=None):
        self.store = store
        self.settings = settings
        self.runner = Runner(store, settings) if runner is None else runner
        self.owns_runner = runner is None
        self.http = httpx.AsyncClient(timeout=10) if http is None else http
        self.owns_http = http is None

    async def aclose(self) -> None:
        if self.owns_runner:
            await self.runner.aclose()
        if self.owns_http:
            await self.http.aclose()

    async def _dispatch(self, item) -> None:
        try:
            if item["kind"] == "webhook":
                result = await self.http.post(self.settings.marketplace_webhook_url,
                                              headers={INTERNAL_TOKEN_HEADER: self.settings.internal_token},
                                              json=item["payload"])
                result.raise_for_status()
            elif item["kind"] == "smtp":
                await asyncio.to_thread(send_mail, self.settings, item["payload"])
            else:
                raise ValueError(f"Tipo de notificación desconocido: {item['kind']}")
        except Exception as error:
            error_text = safe_error(error)
            self.store.retry_outbox(item["id"], retry_delay(item["attempt"]), error_text)
            logger.warning("Notificación %s pendiente de reintento (%s)", item["id"], error_text)
        else:
            self.store.delivered_outbox(item["id"])

    async def _handoff(self, job, error_text: str) -> None:
        trace_id = self.store.start_run(job, PROMPT_VERSION, self.settings.deepseek_model,
                                        SKILLS_VERSION, self.settings.deepseek_seed)
        domain = Domain(self.store, job)
        history = self.store.get_context(job)["history"][-4:]
        excerpt = "\n".join(f"{item['role']}: {item['text'][:300]}" for item in history)
        summary = f"Últimos mensajes:\n{excerpt}\n\nEvento actual:\n{job['text'][:600]}"
        try:
            result = domain.handoff(job["sale_id"], job["chat_id"], error_text[:300], summary, forced=True)
            self.store.trace(trace_id, "fallback", tool="derivar_humano", result=result,
                             metadata={"source": "worker", "reason": error_text})
            output = self.store.fail(job, error_text)
        except Exception as error:
            self.store.finish_run(trace_id, error=safe_error(error))
            raise
        self.store.finish_run(trace_id, output=output)
        if job.get("has_image") and not job.get("image_released"):
            await asyncio.to_thread(delete_review, self.settings, job)

    async def _process(self, job) -> None:
        deadline = retry_deadline(job, time.time())
        if time.time() >= deadline:
            await self._handoff(job, "Se superaron las tres horas de reintentos del agente")
            return
        try:
            output = await self.runner.run(job)
            self.store.complete(job, output)
        except Exception as error:
            error_text = safe_error(error)
            remaining = deadline - time.time()
            if is_transient(error) and remaining > 0:
                self.store.retry(job, error_text, min(retry_delay(job["attempt"]), remaining))
                logger.warning("Turno %s reprogramado (%s)", job["id"], error_text)
            else:
                await self._handoff(job, error_text)
                logger.warning("Turno %s derivado a un operador (%s)", job["id"], error_text)
        else:
            if job.get("has_image") and not job.get("image_released"):
                await asyncio.to_thread(delete_review, self.settings, job)

    async def process_once(self) -> bool:
        outgoing = self.store.claim_outbox()
        if outgoing:
            await self._dispatch(outgoing)
        job = self.store.claim()
        if job:
            await self._process(job)
        return bool(outgoing or job)


async def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s %(message)s")
    logging.getLogger("httpx").setLevel(logging.WARNING)
    settings = Settings.load(require_model=True)
    store = Store(settings.db_path)
    store.initialize()
    worker = Worker(store, settings)
    heartbeat = asyncio.create_task(report_heartbeat(store))
    logger.info("Worker de Mengano Libre listo (%s)", settings.deepseek_model)
    try:
        while True:
            try:
                if not await worker.process_once():
                    await asyncio.sleep(0.3)
            except Exception:
                logger.exception("El worker encontró un error al acceder al trabajo pendiente")
                await asyncio.sleep(1)
    finally:
        heartbeat.cancel()
        await asyncio.gather(heartbeat, return_exceptions=True)
        await worker.aclose()


async def report_heartbeat(store) -> None:
    while True:
        try:
            store.heartbeat()
        except Exception as error:
            logger.warning("No se pudo actualizar el estado del worker (%s)", safe_error(error))
        await asyncio.sleep(5)


if __name__ == "__main__":
    asyncio.run(main())
