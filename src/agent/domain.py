import hashlib
import hmac
import json
from datetime import UTC, datetime
from uuid import uuid4

from .contracts import AgentOutput, ToolResult, Tracking
from .db import Store, iso


def eligibility(sale: dict, now: datetime | None = None) -> dict:
    if sale["status"] == "EN_CAMINO":
        return {"eligible": True, "reason": "not_delivered"}
    if sale["status"] == "CANCELADA":
        return {"eligible": False, "reason": "already_cancelled"}
    if not sale["delivered_at"]:
        return {"eligible": False, "reason": "delivery_date_unknown"}
    current = (now or datetime.now(UTC)).astimezone(UTC).date()
    delivered = datetime.fromisoformat(sale["delivered_at"]).astimezone(UTC).date()
    days = (current - delivered).days
    reason = "within_30_days" if 0 <= days <= 30 else "deadline_exceeded"
    return {"eligible": 0 <= days <= 30, "reason": reason, "days_since_delivery": days}


def verdict_signature(secret: str, review_id: str, chat_id: str, sale_id: str, verdict: str) -> str:
    payload = json.dumps([review_id, chat_id, sale_id, verdict], separators=(",", ":"))
    return hmac.new(secret.encode(), payload.encode(), hashlib.sha256).hexdigest()


def result(ok: bool, reason: str | None = None, **data) -> dict:
    raw = ToolResult(ok=ok, reason=reason, **data).model_dump()
    return {key: value for key, value in raw.items() if value is not None}


class Domain:
    """Business preconditions derived only from the persisted event and case."""

    def __init__(self, store: Store, job: dict):
        self.store = store
        self.job = job
        self.tracked = False

    def _bound(self, sale_id: str, chat_id: str) -> bool:
        return (sale_id, chat_id) == (self.job["sale_id"], self.job["chat_id"])

    def _confirmed(self, case: dict, kind: str) -> bool:
        return case["action"] == "confirm" and case["proposal_kind"] == kind

    def tracking(self, sale_id: str) -> dict:
        if sale_id != self.job["sale_id"]:
            return result(False, "sale_mismatch")
        with self.store.transaction(write=False) as conn:
            sale = self.store._sale(conn, sale_id)
            self.tracked = True
            check = eligibility(sale)
            return result(True, check["reason"], tracked=Tracking.model_validate(sale), eligibility=check)

    def review(self, sale_id: str, chat_id: str, send_photo) -> dict:
        if not self._bound(sale_id, chat_id):
            return result(False, "case_mismatch")
        if not self.tracked:
            return result(False, "consult_sale_first")
        if self.job["kind"] != "message" or not self.job["has_image"]:
            return result(False, "attachment_missing")
        with self.store.transaction() as conn:
            sale = self.store._sale(conn, sale_id)
            if sale["status"] == "CANCELADA":
                return result(False, "already_cancelled")
            own = conn.execute("SELECT id, sent FROM reviews WHERE job_id = ?", (self.job["id"],)).fetchone()
            if own and own["sent"]:
                return result(True, "review_pending", review_id=own["id"])
            if not own:
                current = conn.execute(
                    "SELECT id, verdict FROM reviews WHERE chat_id = ? AND sent = 1 ORDER BY job_id DESC LIMIT 1",
                    (chat_id,),
                ).fetchone()
                if current:
                    if current["verdict"]:
                        return result(False, "already_reviewed", review_id=current["id"])
                    return result(True, "review_pending", review_id=current["id"])
                review_id = f"r-{uuid4().hex}"
                conn.execute(
                    "INSERT INTO reviews(id, chat_id, sale_id, job_id) VALUES (?, ?, ?, ?)",
                    (review_id, chat_id, sale_id, self.job["id"]),
                )
            else:
                review_id = own["id"]
        if not send_photo(review_id):
            with self.store.transaction() as conn:
                conn.execute("DELETE FROM reviews WHERE id = ? AND sent = 0 AND verdict IS NULL", (review_id,))
            return result(False, "attachment_missing")
        with self.store.transaction() as conn:
            conn.execute("UPDATE reviews SET sent = 1 WHERE id = ?", (review_id,))
        return result(True, "review_pending", review_id=review_id)

    def coupon(self, sale_id: str, chat_id: str, amount: float = 5.0) -> dict:
        if not self._bound(sale_id, chat_id):
            return result(False, "case_mismatch")
        if amount != 5.0:
            return result(False, "coupon_amount_must_be_five")
        with self.store.transaction() as conn:
            previous = conn.execute("SELECT * FROM coupons WHERE sale_id = ?", (sale_id,)).fetchone()
            if previous and previous["job_id"] == self.job["id"]:
                return result(True, coupon={"code": previous["code"], "amount": previous["amount"]})
            sale = self.store._sale(conn, sale_id)
            case = self.store._case(conn, self.job, sale)
            if not self._confirmed(case, "accept_coupon"):
                return result(False, "coupon_confirmation_required")
            if sale["status"] == "CANCELADA":
                return result(False, "already_cancelled")
            if previous:
                return result(False, "coupon_already_issued")
            if not case["review"] or case["review"]["verdict"] != "OK":
                return result(False, "approved_damage_review_required")
            code = f"ML5-{uuid4().hex[:12].upper()}"
            conn.execute("INSERT INTO coupons VALUES (?, ?, ?, ?, ?)",
                         (code, self.job["id"], chat_id, sale_id, amount))
            return result(True, coupon={"code": code, "amount": float(amount)})

    @staticmethod
    def _mail(conn, id_suffix: str, subject: str, text: str) -> None:
        key = f"mail-{id_suffix}"
        Store.queue_delivery(conn, key, "smtp", {
            "subject": subject, "text": text, "message_id": f"<{key}@mengano.test>",
        })

    def return_sale(self, sale_id: str, chat_id: str, summary: str) -> dict:
        if not self._bound(sale_id, chat_id):
            return result(False, "case_mismatch")
        with self.store.transaction() as conn:
            existing = conn.execute("SELECT job_id FROM returns WHERE sale_id = ?", (sale_id,)).fetchone()
            if existing and existing["job_id"] == self.job["id"]:
                return result(True, status="CANCELADA")
            if not self.tracked:
                return result(False, "consult_sale_first")
            sale = self.store._sale(conn, sale_id)
            case = self.store._case(conn, self.job, sale)
            if not self._confirmed(case, "confirm_return"):
                return result(False, "return_confirmation_required")
            if not case["eligibility"]["eligible"]:
                return result(False, case["eligibility"]["reason"])
            review = case["review"]
            if review and review["sent"] and review["verdict"] is None:
                return result(False, "review_pending")
            if conn.execute("SELECT 1 FROM coupons WHERE sale_id = ?", (sale_id,)).fetchone():
                return result(False, "coupon_already_issued")
            returned_at = iso()
            conn.execute("UPDATE trackings SET status = 'CANCELADA', updated_at = ? WHERE sale_id = ?",
                         (returned_at, sale_id))
            conn.execute("INSERT INTO returns VALUES (?, ?, ?, ?)", (sale_id, self.job["id"], chat_id, returned_at))
            self._mail(conn, f"return-{sale_id}", f"Devolución iniciada · {sale_id}",
                       f"Venta {sale_id}\nChat {chat_id}\n\n{summary}")
            return result(True, status="CANCELADA")

    def handoff(self, sale_id: str, chat_id: str, reason: str, summary: str, forced: bool = False) -> dict:
        if not self._bound(sale_id, chat_id):
            return result(False, "case_mismatch")
        with self.store.transaction() as conn:
            previous = conn.execute("SELECT number, job_id FROM tickets WHERE chat_id = ?", (chat_id,)).fetchone()
            case = self.store._case(conn, self.job, self.store._sale(conn, sale_id))
            if not forced and not self._confirmed(case, "accept_handoff"):
                return result(False, "handoff_confirmation_required")
            if previous:
                return result(True, ticket_number=previous["number"])
            number = f"ML-CASO-{uuid4().hex[:10].upper()}"
            conn.execute("INSERT INTO tickets VALUES (?, ?, ?, ?, ?)",
                         (number, self.job["id"], chat_id, sale_id, reason))
            self._mail(conn, f"ticket-{number}", f"Derivación a operador · {number}",
                       f"Caso {number}\nVenta {sale_id}\nChat {chat_id}\nMotivo: {reason}\n\n{summary}")
            return result(True, ticket_number=number)

    def validate_output(self, output: AgentOutput) -> AgentOutput:
        is_verdict = self.job["kind"] == "verdict"
        if not output.proposal and not is_verdict and self.job["action"] != "decline":
            return output
        if is_verdict and not self.tracked:
            raise ValueError("Consultá el estado de la venta antes de comunicar el veredicto.")
        if is_verdict and self.job["verdict"] == "NOK" and output.proposal == "confirm_return":
            raise ValueError(
                "El veredicto NOK puede informar cómo solicitar una devolución estándar. "
                "Esperá ese pedido del comprador antes de solicitar confirmación."
            )
        with self.store.transaction(write=False) as conn:
            sale = self.store._sale(conn, self.job["sale_id"])
            case = self.store._case(conn, self.job, sale)
            review = case["review"]
            if case["action"] == "decline" and output.proposal and output.proposal == case["proposal_kind"]:
                raise ValueError("La respuesta debe respetar el rechazo del comprador.")
            if is_verdict and self.job["verdict"] == "OK" and sale["status"] != "CANCELADA":
                coupon = conn.execute("SELECT 1 FROM coupons WHERE sale_id = ?", (sale["sale_id"],)).fetchone()
                if review and review["verdict"] == "OK" and not coupon:
                    if output.proposal != "accept_coupon":
                        raise ValueError(
                            "El veredicto OK requiere consultar la venta, ofrecer el cupón de $5 "
                            "en el mensaje y devolver proposal=accept_coupon."
                        )
            declined_coupon = case["action"] == "decline" and case["proposal_kind"] == "accept_coupon"
            if declined_coupon and sale["status"] != "CANCELADA":
                if case["eligibility"]["eligible"] and output.proposal != "confirm_return":
                    raise ValueError("El rechazo del cupón dentro del plazo requiere pedir confirmación de devolución.")
                if not case["eligibility"]["eligible"] and not case["ticket_number"] and output.proposal != "accept_handoff":
                    raise ValueError("El rechazo del cupón fuera del plazo requiere ofrecer una derivación.")
            if output.proposal == "confirm_return":
                if not self.tracked or not case["eligibility"]["eligible"]:
                    raise ValueError("confirm_return requiere consultar una venta elegible en este turno.")
                if conn.execute("SELECT 1 FROM coupons WHERE sale_id = ?", (sale["sale_id"],)).fetchone():
                    raise ValueError("El cupón ya fue emitido para esta venta.")
                if review and review["sent"] and review["verdict"] is None:
                    raise ValueError("Esperá el resultado de la revisión antes de ofrecer una devolución.")
            elif output.proposal == "accept_coupon":
                if not review or review["verdict"] != "OK" or sale["status"] == "CANCELADA":
                    raise ValueError("accept_coupon requiere un veredicto OK sobre una venta activa.")
                if conn.execute("SELECT 1 FROM coupons WHERE sale_id = ?", (sale["sale_id"],)).fetchone():
                    raise ValueError("El cupón ya fue emitido para esta venta.")
            elif output.proposal == "accept_handoff" and case["ticket_number"]:
                raise ValueError(f"Ya existe una derivación con número {case['ticket_number']}.")
        return output
