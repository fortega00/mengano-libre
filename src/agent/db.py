import hashlib
import json
import re
import sqlite3
import time
import unicodedata
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

from .contracts import AgentOutput, MessageEvent, purchase_status
from .schema import SCHEMA

LEASE_SECONDS = 600


class UnknownSale(LookupError):
    pass


class Conflict(ValueError):
    pass


def iso(moment: datetime | None = None) -> str:
    return (moment or datetime.now(UTC)).isoformat(timespec="milliseconds")


def as_dict(row: sqlite3.Row | None) -> dict | None:
    return dict(row) if row is not None else None


def encode(value) -> str:
    return json.dumps(value, ensure_ascii=False, default=str)


def inferred_consent(text: str, kind: str) -> str | None:
    folded = unicodedata.normalize("NFKD", text.casefold())
    plain = "".join(char for char in folded if not unicodedata.combining(char))
    words = " ".join(re.findall(r"[a-z0-9]+", plain))
    common_yes = {"si", "dale", "ok", "de acuerdo", "si dale", "si por favor", "confirmo", "acepto"}
    yes = {
        "confirm_return": {"confirmo la devolucion", "si confirmo", "si confirmo la devolucion", "si quiero devolverlo"},
        "accept_coupon": {"acepto el cupon", "si acepto", "si acepto el cupon", "quiero el cupon"},
        "accept_handoff": {"acepto la derivacion", "si derivalo", "si quiero hablar con un operador", "pasame con un operador"},
    }
    no = {
        "confirm_return": {"no quiero devolverlo", "no confirmo"},
        "accept_coupon": {"no quiero el cupon", "rechazo el cupon", "prefiero devolverlo", "prefiero la devolucion",
                          "no prefiero devolverlo", "no quiero el cupon quiero devolverlo"},
        "accept_handoff": {"no quiero hablar con un operador"},
    }
    if words in common_yes or words in yes[kind]:
        return "confirm"
    if words in {"no", "no gracias", "cancelar", "no acepto"} or words in no[kind]:
        return "decline"
    return None


class Store:
    def __init__(self, path: Path | str):
        self.path = Path(path)

    @contextmanager
    def transaction(self, write: bool = True):
        conn = sqlite3.connect(self.path, timeout=10, isolation_level=None)
        conn.row_factory = sqlite3.Row
        try:
            conn.execute("PRAGMA foreign_keys = ON")
            conn.execute("BEGIN IMMEDIATE" if write else "BEGIN")
            yield conn
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        finally:
            conn.close()

    def initialize(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        conn = sqlite3.connect(self.path, timeout=10)
        try:
            conn.execute("PRAGMA journal_mode = WAL")
            conn.executescript(SCHEMA)
            conn.execute("BEGIN IMMEDIATE")
            for table, columns in {
                "runs": {"attempt": "INTEGER", "context": "TEXT"},
                "traces": {"created_at": "TEXT", "metadata": "TEXT"},
            }.items():
                present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}
                for name, kind in columns.items():
                    if name not in present:
                        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {kind}")
            now = datetime.now(UTC)
            samples = (
                ("ML-1001", "Cafetera italiana", "EN_CAMINO", "Centro de distribución de Rosario", None),
                ("ML-1002", "Auriculares inalámbricos", "ENTREGADA", "Entregado en domicilio", 8),
                ("ML-1003", "Mochila urbana", "ENTREGADA", "Entregado en domicilio", 41),
                ("ML-1004", "Lámpara de escritorio", "ENTREGADA", "Entregado en domicilio", 14),
                ("ML-1005", "Set de vasos", "ENTREGADA", "Entregado en domicilio", 30),
            )
            for sale_id, product, status, location, days in samples:
                delivered = iso(now - timedelta(days=days)) if days is not None else None
                updated = delivered or iso(now - timedelta(hours=2))
                conn.execute(
                    "INSERT OR IGNORE INTO trackings VALUES (?, ?, ?, ?, ?, ?)",
                    (sale_id, product, status, location, delivered, updated),
                )
            conn.commit()
        finally:
            conn.close()

    @staticmethod
    def _sale(conn, sale_id: str) -> dict:
        sale = conn.execute("SELECT * FROM trackings WHERE sale_id = ?", (sale_id,)).fetchone()
        if not sale:
            raise UnknownSale("La venta solicitada no existe.")
        return dict(sale)

    def sales(self) -> list[dict]:
        with self.transaction(write=False) as conn:
            return [dict(row) for row in conn.execute("SELECT * FROM trackings ORDER BY sale_id")]

    @staticmethod
    def _check_chat(conn, chat_id: str, sale_id: str) -> sqlite3.Row | None:
        row = conn.execute("SELECT * FROM chats WHERE chat_id = ?", (chat_id,)).fetchone()
        if row and row["sale_id"] != sale_id:
            raise Conflict("Este chat está asociado a otra venta.")
        return row

    @staticmethod
    def _key(kind: str, event_id: str) -> str:
        return hashlib.sha256(f"{kind}:{event_id}".encode()).hexdigest()

    @staticmethod
    def _active(conn, chat_id: str) -> sqlite3.Row | None:
        return conn.execute(
            "SELECT id, kind FROM proposals WHERE chat_id = ? AND status = 'OPEN'", (chat_id,)
        ).fetchone()

    def enqueue_message(self, event: MessageEvent, has_image: bool) -> tuple[dict, bool]:
        with self.transaction() as conn:
            self._sale(conn, event.sale_id)
            chat = self._check_chat(conn, event.chat_id, event.sale_id)
            key = self._key("message", event.event_id)
            prior = conn.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
            if prior:
                if (prior["chat_id"], prior["sale_id"]) != (event.chat_id, event.sale_id):
                    raise Conflict("El identificador de evento ya está en uso.")
                return self._job(prior), False
            now = time.time()
            if not chat:
                conn.execute(
                    "INSERT INTO chats(chat_id, sale_id, created_at) VALUES (?, ?, ?)",
                    (event.chat_id, event.sale_id, now),
                )
            active = self._active(conn, event.chat_id)
            action, proposal_id = event.action, event.proposal_id
            if action:
                if not active or active["id"] != proposal_id:
                    raise Conflict("La propuesta ya cambió. Actualizá el chat y volvé a responder.")
            elif active and not has_image:
                action = inferred_consent(event.message, active["kind"])
                proposal_id = active["id"] if action else None
            job_id = conn.execute(
                """INSERT INTO jobs(event_id, idempotency_key, chat_id, sale_id, kind, text, has_image,
                   action, proposal_id, received_at, next_retry_at)
                   VALUES (?, ?, ?, ?, 'message', ?, ?, ?, ?, ?, ?)""",
                (event.event_id, key, event.chat_id, event.sale_id, event.message.strip(), has_image,
                 action, proposal_id, now, now),
            ).lastrowid
            conn.execute(
                """INSERT INTO messages(id, job_id, chat_id, role, text, created_at, has_image)
                   VALUES (?, ?, ?, 'buyer', ?, ?, ?)""",
                (event.event_id, job_id, event.chat_id, event.message.strip(), iso(), has_image),
            )
            return self._job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()), True

    def existing_message(self, event: MessageEvent) -> dict | None:
        with self.transaction(write=False) as conn:
            row = conn.execute(
                "SELECT * FROM jobs WHERE idempotency_key = ?", (self._key("message", event.event_id),),
            ).fetchone()
            if row and (row["chat_id"], row["sale_id"]) != (event.chat_id, event.sale_id):
                raise Conflict("El identificador de evento ya está en uso.")
            return self._job(row) if row else None

    def enqueue_verdict(self, review_id: str, chat_id: str, sale_id: str, verdict: str) -> tuple[dict, bool]:
        with self.transaction() as conn:
            review = conn.execute("SELECT * FROM reviews WHERE id = ?", (review_id,)).fetchone()
            if not review or (review["chat_id"], review["sale_id"]) != (chat_id, sale_id):
                raise LookupError("No se encontró la revisión.")
            if review["verdict"] and review["verdict"] != verdict:
                raise Conflict("La revisión ya tiene un veredicto.")
            event_id = f"review-{review_id}"
            key = self._key("verdict", event_id)
            prior = conn.execute("SELECT * FROM jobs WHERE idempotency_key = ?", (key,)).fetchone()
            if prior:
                return self._job(prior), False
            now = time.time()
            job_id = conn.execute(
                """INSERT INTO jobs(event_id, idempotency_key, chat_id, sale_id, kind, text,
                   review_id, verdict, received_at, next_retry_at)
                   VALUES (?, ?, ?, ?, 'verdict', '', ?, ?, ?, ?)""",
                (event_id, key, chat_id, sale_id, review_id, verdict, now, now),
            ).lastrowid
            conn.execute("UPDATE reviews SET verdict = ? WHERE id = ?", (verdict, review_id))
            return self._job(conn.execute("SELECT * FROM jobs WHERE id = ?", (job_id,)).fetchone()), True

    @staticmethod
    def _job(row: sqlite3.Row) -> dict:
        job = dict(row)
        job["has_image"] = bool(job["has_image"])
        return job

    def claim(self) -> dict | None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                "UPDATE jobs SET status = 'PENDING', lease_until = NULL WHERE status = 'RUNNING' AND lease_until <= ?",
                (now,),
            )
            row = conn.execute(
                """SELECT j.id FROM jobs j WHERE j.status = 'PENDING' AND j.next_retry_at <= ?
                   AND NOT EXISTS (SELECT 1 FROM jobs p WHERE p.chat_id = j.chat_id AND p.id < j.id
                                   AND p.status IN ('PENDING', 'RUNNING'))
                   AND NOT EXISTS (SELECT 1 FROM jobs WHERE status = 'RUNNING')
                   ORDER BY j.next_retry_at, j.id LIMIT 1""",
                (now,),
            ).fetchone()
            if not row:
                return None
            claimed = conn.execute(
                """UPDATE jobs SET status = 'RUNNING', attempt = attempt + 1, lease_until = ?
                   WHERE id = ? RETURNING *""",
                (now + LEASE_SECONDS, row["id"]),
            ).fetchone()
            return self._job(claimed)

    def retry(self, job: dict, error: str, delay_seconds: float) -> None:
        now = time.time()
        with self.transaction() as conn:
            cursor = conn.execute(
                """UPDATE jobs SET status = 'PENDING', lease_until = NULL, error = ?,
                   first_failed_at = COALESCE(first_failed_at, ?), next_retry_at = ?
                   WHERE id = ? AND status = 'RUNNING' AND attempt = ?""",
                (error, now, now + delay_seconds, job["id"], job["attempt"]),
            )
            if cursor.rowcount:
                self._trace_job(conn, job, "PENDING", error, next_retry_at=now + delay_seconds)

    @staticmethod
    def _messages(conn, chat_id: str, before_job_id: int | None = None) -> list[dict]:
        sql = "SELECT id, role, text, created_at, has_image FROM messages WHERE chat_id = ?"
        args = (chat_id,)
        if before_job_id is not None:
            sql += " AND job_id < ?"
            args += (before_job_id,)
        return [
            dict(row, has_image=bool(row["has_image"]))
            for row in conn.execute(sql + " ORDER BY seq", args)
        ]

    @staticmethod
    def _case(conn, job: dict, sale: dict) -> dict:
        from .domain import eligibility

        chat_id = job["chat_id"]
        review = as_dict(conn.execute(
            """SELECT id, sent, processed_verdict AS verdict, job_id FROM reviews
               WHERE chat_id = ? ORDER BY job_id DESC LIMIT 1""",
            (chat_id,),
        ).fetchone())
        if review and job["kind"] == "verdict" and job["review_id"] == review["id"]:
            review["verdict"] = job["verdict"]
        active = as_dict(Store._active(conn, chat_id))
        action = job["action"] if active and active["id"] == job["proposal_id"] else None
        coupon = as_dict(conn.execute(
            "SELECT code, amount FROM coupons WHERE chat_id = ?", (chat_id,),
        ).fetchone())
        ticket = conn.execute("SELECT number FROM tickets WHERE chat_id = ?", (chat_id,)).fetchone()
        return {
            "review": review, "proposal": active, "coupon": coupon,
            "ticket_number": ticket["number"] if ticket else None,
            "eligibility": eligibility(sale), "action": action,
            "proposal_kind": active["kind"] if active else None,
        }

    def get_context(self, job: dict) -> dict:
        with self.transaction(write=False) as conn:
            sale = self._sale(conn, job["sale_id"])
            chat = self._check_chat(conn, job["chat_id"], job["sale_id"])
            return {
                "sale": sale, "case": self._case(conn, job, sale),
                "history": self._messages(conn, job["chat_id"], job["id"]),
                "summary": {"text": chat["summary"], "through_message_id": chat["summary_through"]}
                if chat and chat["summary"] else None,
            }

    def save_summary(self, chat_id: str, summary: str, through_message_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE chats SET summary = ?, summary_through = ? WHERE chat_id = ?",
                (summary, through_message_id, chat_id),
            )

    def snapshot(self, chat_id: str, sale_id: str) -> dict:
        with self.transaction(write=False) as conn:
            sale = self._sale(conn, sale_id)
            self._check_chat(conn, chat_id, sale_id)
            ticket = conn.execute("SELECT number FROM tickets WHERE chat_id = ?", (chat_id,)).fetchone()
            pending = conn.execute(
                "SELECT 1 FROM jobs WHERE chat_id = ? AND status IN ('PENDING', 'RUNNING') LIMIT 1",
                (chat_id,),
            ).fetchone()
            return {
                "chat_id": chat_id, "sale": sale, "messages": self._messages(conn, chat_id),
                "active_proposal": as_dict(self._active(conn, chat_id)), "pending": bool(pending),
                "coupons": [dict(row) for row in conn.execute(
                    "SELECT code, amount FROM coupons WHERE chat_id = ?", (chat_id,)
                )],
                "ticket_number": ticket["number"] if ticket else None,
            }

    @staticmethod
    def queue_delivery(conn, delivery_id: str, kind: str, payload: dict) -> None:
        conn.execute(
            "INSERT OR IGNORE INTO outbox(id, kind, payload, next_retry_at) VALUES (?, ?, ?, ?)",
            (delivery_id, kind, encode(payload), time.time()),
        )

    def _close_job(self, job: dict, output: AgentOutput, status: str, error: str | None = None) -> None:
        with self.transaction() as conn:
            row = conn.execute("SELECT status, attempt FROM jobs WHERE id = ?", (job["id"],)).fetchone()
            if row["status"] != "RUNNING" or row["attempt"] != job["attempt"]:
                return
            chat_id = job["chat_id"]
            if job["action"] and job["proposal_id"]:
                conn.execute(
                    "UPDATE proposals SET status = ? WHERE id = ? AND chat_id = ? AND status = 'OPEN'",
                    ("CONFIRMED" if job["action"] == "confirm" else "DECLINED", job["proposal_id"], chat_id),
                )
            active = self._active(conn, chat_id)
            new_proposal = output.proposal and (not active or active["kind"] != output.proposal or job["kind"] == "verdict")
            if new_proposal or job["kind"] == "verdict" or status == "NEEDS_HUMAN":
                conn.execute(
                    "UPDATE proposals SET status = 'REPLACED' WHERE chat_id = ? AND status = 'OPEN'", (chat_id,),
                )
            elif job["has_image"]:
                conn.execute(
                    """UPDATE proposals SET status = 'REPLACED'
                       WHERE chat_id = ? AND status = 'OPEN' AND kind = 'confirm_return'
                       AND EXISTS (SELECT 1 FROM reviews WHERE job_id = ? AND sent = 1)""", (chat_id, job["id"]),
                )
            if new_proposal:
                conn.execute(
                    "INSERT INTO proposals(id, chat_id, kind, job_id) VALUES (?, ?, ?, ?)",
                    (f"p-{uuid4().hex}", chat_id, output.proposal, job["id"]),
                )
            if job["kind"] == "verdict":
                conn.execute(
                    "UPDATE reviews SET processed_verdict = ? WHERE id = ?", (job["verdict"], job["review_id"]),
                )
            conn.execute(
                """INSERT INTO messages(id, job_id, chat_id, role, text, created_at)
                   VALUES (?, ?, ?, 'assistant', ?, ?)""",
                (f"assistant:{job['id']}", job["id"], chat_id, output.message, iso()),
            )
            conn.execute(
                "UPDATE jobs SET status = ?, lease_until = NULL, error = ? WHERE id = ?",
                (status, error, job["id"]),
            )
            sale = self._sale(conn, job["sale_id"])
            case = self._case(conn, job, sale)
            delivery_id = f"reply-{job['id']}"
            self.queue_delivery(conn, delivery_id, "webhook", {
                "delivery_id": delivery_id, "chat_id": chat_id, "sale_id": job["sale_id"],
                "message": output.message, "sale_status": purchase_status(sale["status"]),
                "coupon": case["coupon"], "ticket_number": case["ticket_number"],
                "proposal": case["proposal"],
            })
            self._trace_job(conn, job, status, error, delivery_id=delivery_id)

    def complete(self, job: dict, output: AgentOutput) -> None:
        self._close_job(job, output, "DONE")

    def fail(self, job: dict, error: str) -> AgentOutput:
        case = self.get_context(job)["case"]
        message = "Un operador de Mengano Libre va a retomar tu consulta."
        if case["ticket_number"]:
            message += f" Tu número de caso es {case['ticket_number']}."
        output = AgentOutput(message=message)
        self._close_job(job, output, "NEEDS_HUMAN", error)
        return output

    def claim_outbox(self) -> dict | None:
        now = time.time()
        with self.transaction() as conn:
            conn.execute(
                """UPDATE outbox SET status = 'PENDING', lease_until = NULL
                   WHERE status = 'SENDING' AND lease_until <= ?""",
                (now,),
            )
            row = conn.execute(
                """UPDATE outbox SET status = 'SENDING', lease_until = ?, attempt = attempt + 1
                   WHERE id = (SELECT id FROM outbox WHERE status = 'PENDING' AND next_retry_at <= ?
                               ORDER BY next_retry_at, rowid LIMIT 1) RETURNING *""",
                (now + LEASE_SECONDS, now),
            ).fetchone()
            if not row:
                return None
            payload = json.loads(row["payload"])
            if row["kind"] == "webhook":
                # Old pending notifications can still carry a seller tracking status.
                payload["sale_status"] = purchase_status(payload["sale_status"])
            return dict(row, payload=payload)

    def delivered_outbox(self, delivery_id: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                "UPDATE outbox SET status = 'SENT', lease_until = NULL, error = NULL WHERE id = ?",
                (delivery_id,),
            )

    def retry_outbox(self, delivery_id: str, delay_seconds: float, error: str) -> None:
        with self.transaction() as conn:
            conn.execute(
                """UPDATE outbox SET status = 'PENDING', lease_until = NULL, next_retry_at = ?,
                   error = ? WHERE id = ?""",
                (time.time() + delay_seconds, error, delivery_id),
            )

    def start_run(self, job: dict, prompt_version: str, model_name: str, skills_version: str, seed: int) -> str:
        run_id = uuid4().hex
        inputs = {key: job[key] for key in (
            "event_id", "chat_id", "sale_id", "kind", "text", "has_image", "action", "proposal_id", "review_id", "verdict",
        )}
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO runs(id, job_id, prompt_version, model_name, skills_version, seed, input, started_at, attempt)
                   VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)""",
                (run_id, job["id"], prompt_version, model_name, skills_version, seed, encode(inputs), iso(), job["attempt"]),
            )
        return run_id

    def set_run_context(self, run_id: str, context: dict) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE runs SET context = ? WHERE id = ?", (encode(context), run_id))

    def trace(self, run_id: str, kind: str, **details) -> int:
        with self.transaction() as conn:
            return self._trace(conn, run_id, kind, **details)

    @staticmethod
    def _trace(conn, run_id: str, kind: str, **details) -> int:
        sequence = conn.execute(
            "SELECT COALESCE(MAX(step_number), 0) + 1 FROM traces WHERE run_id = ?", (run_id,),
        ).fetchone()[0]
        conn.execute(
            """INSERT INTO traces(run_id, step_number, kind, latency_ms, prompt_tokens, completion_tokens,
               cached_tokens, cost_usd, tool, args, result, error, status_code, created_at, metadata)
               VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)""",
            (run_id, sequence, kind, details.get("latency_ms"), details.get("prompt_tokens"),
             details.get("completion_tokens"), details.get("cached_tokens"), details.get("cost_usd"),
             details.get("tool"), encode(details["args"]) if "args" in details else None,
             encode(details["result"]) if "result" in details else None, details.get("error"),
             details.get("status_code"), iso(), encode(details["metadata"]) if "metadata" in details else None),
        )
        return sequence

    @staticmethod
    def _trace_job(conn, job: dict, status: str, error: str | None, **metadata) -> None:
        run = conn.execute("SELECT id FROM runs WHERE job_id = ? AND attempt = ? ORDER BY rowid DESC LIMIT 1",
                           (job["id"], job["attempt"])).fetchone()
        if run:
            Store._trace(conn, run["id"], "job", result={"status": status}, error=error, metadata=metadata)

    def finish_run(self, run_id: str, output=None, error: str | None = None) -> None:
        if isinstance(output, AgentOutput):
            output = output.model_dump()
        with self.transaction() as conn:
            conn.execute("UPDATE runs SET output = ?, error = ?, finished_at = ? WHERE id = ?",
                         (encode(output) if output is not None else None, error, iso(), run_id))

    def list_runs(self, event_id: str | None, chat_id: str | None, limit: int) -> list[dict]:
        with self.transaction(write=False) as conn:
            return [dict(row) for row in conn.execute(
                """SELECT r.id AS trace_id, j.event_id, j.chat_id, j.sale_id, r.attempt, j.status AS job_status,
                   r.model_name, r.started_at, r.finished_at, r.error
                   FROM runs AS r JOIN jobs AS j ON j.id = r.job_id
                   WHERE (? IS NULL OR j.event_id = ?) AND (? IS NULL OR j.chat_id = ?)
                   ORDER BY r.started_at DESC, r.rowid DESC LIMIT ?""",
                (event_id, event_id, chat_id, chat_id, limit),
            )]

    def read_trace(self, run_id: str) -> dict | None:
        with self.transaction(write=False) as conn:
            run = as_dict(conn.execute(
                """SELECT r.id AS trace_id, r.job_id, r.attempt, r.input, r.context, r.output,
                   r.error, r.started_at, r.finished_at, r.prompt_version, r.skills_version, r.model_name,
                   j.status AS job_status, j.attempt AS latest_job_attempt, j.error AS job_error,
                   j.next_retry_at, j.first_failed_at, j.received_at
                   FROM runs AS r JOIN jobs AS j ON j.id = r.job_id WHERE r.id = ?""", (run_id,),
            ).fetchone())
            if run is None:
                return None
            steps = [dict(row) for row in conn.execute(
                "SELECT * FROM traces WHERE run_id = ? ORDER BY step_number", (run_id,),
            )]
        for key in ("input", "output", "context"):
            run[key] = json.loads(run[key]) if run[key] is not None else None
        for step in steps:
            del step["run_id"]
            for key in ("args", "result", "metadata"):
                step[key] = json.loads(step[key]) if step[key] is not None else None
        run["steps"] = steps
        return run

    def model_usage(self) -> list[dict]:
        with self.transaction(write=False) as conn:
            return [dict(row) for row in conn.execute(
                """SELECT prompt_tokens, completion_tokens, cached_tokens, cost_usd FROM traces WHERE kind = 'model'""",
            )]

    def start_eval(self, suite_id: str, model: str, judge: str, prompt: str, dataset: str, expected: int) -> None:
        with self.transaction() as conn:
            conn.execute("INSERT INTO eval_suites VALUES (?, ?, NULL, ?, ?, ?, ?, ?)",
                         (suite_id, iso(), model, judge, prompt, dataset, expected))

    def finish_eval(self, suite_id: str) -> None:
        with self.transaction() as conn:
            conn.execute("UPDATE eval_suites SET finished_at = ? WHERE id = ?", (iso(), suite_id))

    def record_eval(self, suite_id: str, case_id: str, status: str, report: dict) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO eval_attempts VALUES (?, ?, ?, ?)
                   ON CONFLICT(suite_id, case_id) DO UPDATE SET status=excluded.status, report=excluded.report""",
                (suite_id, case_id, status, encode(report)),
            )

    def read_eval(self, suite_id: str = "latest") -> dict | None:
        with self.transaction(write=False) as conn:
            if suite_id == "latest":
                row = conn.execute("SELECT * FROM eval_suites ORDER BY started_at DESC, rowid DESC LIMIT 1").fetchone()
            else:
                row = conn.execute("SELECT * FROM eval_suites WHERE id = ?", (suite_id,)).fetchone()
            if row is None:
                return None
            suite = dict(row)
            suite["cases"] = [
                json.loads(row["report"]) | {"case_id": row["case_id"], "status": row["status"]}
                for row in conn.execute("SELECT * FROM eval_attempts WHERE suite_id = ? ORDER BY case_id", (suite["id"],))
            ]
            return suite

    def heartbeat(self) -> None:
        with self.transaction() as conn:
            conn.execute(
                """INSERT INTO worker_status VALUES (1, ?)
                   ON CONFLICT(id) DO UPDATE SET heartbeat_at = excluded.heartbeat_at""",
                (time.time(),),
            )

    def worker_ready(self) -> bool:
        with self.transaction(write=False) as conn:
            row = conn.execute("SELECT heartbeat_at FROM worker_status WHERE id = 1").fetchone()
            return bool(row and time.time() - row["heartbeat_at"] < 15)
